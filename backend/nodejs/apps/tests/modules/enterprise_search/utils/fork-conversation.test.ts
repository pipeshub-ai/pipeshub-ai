import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Types } from 'mongoose'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import { ChatAnswerClosure } from '../../../../src/modules/enterprise_search/schema/chat.answer.closure.schema'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ConflictError, ForbiddenError, NotFoundError, InternalServerError, ServiceUnavailableError } from '../../../../src/libs/errors/http.errors'
import {
  buildForkTitle,
  forkTitleFor,
  FORK_TITLE_MAX_LENGTH,
  FORK_TITLE_PREFIX,
  stripMessageForCopy,
  copyArtifactsForFork as copyArtifactsForForkUnbound,
  copySessionUpToMessage as copySessionUpToMessageUnbound,
  createCompareBranch,
  resolveForkProjectId,
  resolveForkOrigin,
  resolveForks,
  expirePendingApprovals,
  FORK_COPY_BATCH_SIZE,
  othersWroteFrom,
  replaceTurnWithBranch,
  redactMarkedCitationRows,
  sourcesForCopier,
} from '../../../../src/modules/enterprise_search/utils/fork-conversation'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { SESSION_FORK_MAX_MESSAGES } from '../../../../src/modules/agent-harness/domain/session-forks'
import { FOREIGN_TURN_STUB } from '../../../../src/modules/agent-harness/domain/session-audience'
import * as handOvers from '../../../../src/libs/repositories/conversation/hand-overs/mongo'
import { FakeAIBackend, fakeReplicaSetSession, FakeQuery, InMemoryChatStore, oid } from '../controller/chat-test-harness'
import Citation from '../../../../src/modules/enterprise_search/schema/citation.schema'
import { labelContentHash, labelStateOf } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { configureVisibility, rememberAnswerClosures, resetVisibility, visibleRows, type ReaderRow } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { memoryClosureStore, type Row } from '../services/conversation/privacy/closure-world'
import { conversationExtensions, useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import type { ChatSessionDto } from '../../../../src/libs/repositories/conversation/types'
import { withMemories } from '../../../../src/modules/agent-harness/domain/sources-read'
import { configureHeldSources } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import type { TurnSession } from '../../../../src/modules/enterprise_search/types/conversation.interfaces'
import { asRequestUser } from '../../../helpers/request-org-context'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

// As the fork route runs them: in the org of the request, which is the org each is given (the copy's, the source's).
const copySessionUpToMessage = ((...args: Parameters<typeof copySessionUpToMessageUnbound>) =>
  asRequestUser({ orgId: args[3] }, () => copySessionUpToMessageUnbound(...args))) as typeof copySessionUpToMessageUnbound
const copyArtifactsForFork = ((...args: Parameters<typeof copyArtifactsForForkUnbound>) =>
  asRequestUser({ orgId: String(args[0].orgId) }, () => copyArtifactsForForkUnbound(...args))) as typeof copyArtifactsForForkUnbound

describe('fork-conversation helpers', () => {
  it('buildForkTitle prefixes the original title', () => {
    expect(buildForkTitle('Q3 review')).to.equal(`${FORK_TITLE_PREFIX}Q3 review`)
  })

  it('buildForkTitle falls back when the title is blank', () => {
    expect(buildForkTitle('   ')).to.equal(`${FORK_TITLE_PREFIX}Untitled`)
    expect(buildForkTitle(undefined)).to.equal(`${FORK_TITLE_PREFIX}Untitled`)
  })

  it('buildForkTitle stays within the title length limit', () => {
    const titled = buildForkTitle('x'.repeat(300))
    expect(titled.length).to.equal(FORK_TITLE_MAX_LENGTH)
    expect(titled.startsWith(FORK_TITLE_PREFIX)).to.equal(true)
  })

  it('stripMessageForCopy drops identity, addressing, and feedback', () => {
    const copied = stripMessageForCopy({
      _id: new Types.ObjectId(),
      sessionId: new Types.ObjectId(),
      orgId: new Types.ObjectId(),
      seq: 4,
      createdAt: new Date(),
      updatedAt: new Date(),
      feedback: [{ isHelpful: true }],
      messageType: 'bot_response',
      content: 'Q3 sales were 4M.',
      citations: [{ citationId: new Types.ObjectId(), relevanceScore: 0.9 }],
    })
    expect(copied).to.deep.include({
      messageType: 'bot_response',
      content: 'Q3 sales were 4M.',
    })
    expect(copied).to.not.have.property('_id')
    expect(copied).to.not.have.property('sessionId')
    expect(copied).to.not.have.property('seq')
    expect(copied).to.not.have.property('feedback')
    expect(copied.citations).to.have.length(1)
  })
})

describe('copySessionUpToMessage', () => {
  afterEach(() => {
    sinon.restore()
  })

  it('copies the session and messages up to the fork point, leaving the source unchanged', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({
      orgId,
      userId: owner,
      initiator: owner,
      title: 'Quarterly numbers',
      sessionType: 'chat',
    })
    store.addMessage(source, { messageType: 'user_query', content: 'What were Q3 sales?' })
    const mid = store.addMessage(source, { messageType: 'bot_response', content: 'Q3 sales were 4M.' })
    store.addMessage(source, { messageType: 'user_query', content: 'And Q4?' })
    store.addMessage(source, { messageType: 'bot_response', content: 'Q4 is not in yet.' })
    const sourceMessageCount = store.messagesOf(source._id).length

    const result = await copySessionUpToMessage(
      source,
      String(mid._id),
      String(owner),
      String(orgId),
      { sessionType: 'chat' },
    )

    expect(result.messageCount).to.equal(2)
    expect(result.conversation.title).to.equal('Fork of Quarterly numbers')
    expect(String(result.conversation.userId)).to.equal(String(owner))
    expect(result.conversation.isShared).to.equal(false)
    expect(store.messagesOf(source._id)).to.have.length(sourceMessageCount)
    expect(store.session(source._id)?.title).to.equal('Quarterly numbers')

    const forked = store.messagesOf(result.conversation._id)
    expect(forked.map((m) => m.content)).to.deep.equal([
      'What were Q3 sales?',
      'Q3 sales were 4M.',
    ])
    expect(forked.every((m) => String(m.sessionId) === String(result.conversation._id))).to.equal(true)
  })

  it('a copy keeps what its run read and what the answers it was given used', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Sources', sessionType: 'chat' })
    const sourcesRead = { recordIds: [], complete: true }
    const sourcesGiven = { recordIds: ['rec-1'], read: ['rec-2'], complete: true }
    store.addMessage(source, { messageType: 'user_query', content: 'again?' })
    const last = store.addMessage(source, { messageType: 'bot_response', content: 'Again.', sourcesRead, sourcesGiven })

    const result = await copySessionUpToMessage(source, String(last._id), String(owner), String(orgId), { sessionType: 'chat' })

    const copy = store.messagesOf(result.conversation._id).find((m) => m.messageType === 'bot_response')
    // An ordinary chat's answer from before its list said so: the copy says that no memory reached it, nor came with what it was given.
    expect(copy).to.deep.include({ copied: true, sourcesRead: { ...sourcesRead, memories: false }, sourcesGiven: { ...sourcesGiven, memories: false } })
  })

  it('a citation already redacted: rows that cite or read its record, or cannot say what they read, lose their tool results', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Redacted', sessionType: 'chat' })
    const marked = store.addCitation({
      content: '', chunkIndex: 0, citationType: 'vectordb|document',
      metadata: { origin: 'UPLOAD', mimeType: 'application/pdf', recordId: 'gone-1', orgId: String(orgId), recordName: '', recordDeleted: true },
    })
    sinon.stub(Citation, 'find').callsFake(((filter: { _id: { $in: unknown[] } }) => {
      const ids = filter._id.$in.map(String)
      return new FakeQuery(() => store.citations.filter((c) => ids.includes(String(c._id))).map((c) => c.toObject()))
    }) as never)
    const preview = 'deleted record preview'
    const parts = [{ type: 'tool', toolName: 'search', resultPreview: preview }]
    store.addMessage(source, { messageType: 'user_query', content: 'q' })
    store.addMessage(source, { messageType: 'bot_response', content: 'cites', citations: [{ citationId: marked._id }], parts, sourcesRead: { recordIds: ['gone-1'] } })
    store.addMessage(source, { messageType: 'bot_response', content: 'read it', parts, sourcesRead: { recordIds: ['gone-1'] } })
    store.addMessage(source, { messageType: 'bot_response', content: 'other', parts, sourcesRead: { recordIds: ['kept'] } })
    const counted = { recordIds: ['gone-1'], complete: true, counted: ['gone-1'] }
    store.addMessage(source, { messageType: 'bot_response', content: 'counted it', parts, sourcesRead: counted, sourcesGiven: { recordIds: [], complete: true } } as never)
    store.addMessage(source, { messageType: 'bot_response', content: 'counted it, given it', parts, sourcesRead: counted, sourcesGiven: { recordIds: ['gone-1'], complete: true } } as never)
    store.addMessage(source, { messageType: 'bot_response', content: 'unknown', parts })
    const last = store.addMessage(source, { messageType: 'bot_response', content: 'remembered', parts, sourcesRead: withMemories({ recordIds: ['kept'], complete: true }) })

    const result = await copySessionUpToMessage(source, String(last._id), String(owner), String(orgId), { sessionType: 'chat' })

    const copies = store.messagesOf(result.conversation._id)
    const kept = copies
      .filter((m) => JSON.stringify(m.parts ?? []).includes(preview))
      .map((m) => m.content)
    expect(kept).to.deep.equal(['other', 'counted it', 'remembered'])
    // That a memory reached it goes with the copy.
    expect(copies.find((m) => m.content === 'remembered')?.sourcesRead).to.include({ memories: true })
  })

  for (const [where, between] of [['the same batch', 0], ['a later batch', 200]] as const)
    describe(`an answer given nothing a memory reached, after one a memory reached, in ${where}`, () => {
      const none = { recordIds: [], complete: true }
      const chat = () => {
        const store = new InMemoryChatStore()
        store.install()
        const orgId = oid()
        const owner = oid()
        const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Long', sessionType: 'chat' })
        store.addMessage(source, { messageType: 'user_query', content: 'q' })
        store.addMessage(source, { messageType: 'bot_response', content: 'remembered', sourcesRead: { ...none, memories: true }, sourcesGiven: none } as never)
        for (let i = 0; i < between; i += 1) store.addMessage(source, { messageType: 'user_query', content: `between ${i}` })
        const last = store.addMessage(source, { messageType: 'bot_response', content: 'apart', runId: 'run-old', sourcesRead: none, sourcesGiven: { ...none, memories: false } } as never)
        sinon.stub(ChatAnswerClosure, 'deleteMany').resolves({ deletedCount: 0 } as never)
        return { store, copy: () => copySessionUpToMessage(source, String(last._id), String(owner), String(orgId), { sessionType: 'chat' }) }
      }
      afterEach(() => configureHeldSources(undefined))

      it('its copy says that no memory reached it', async () => {
        configureHeldSources(undefined, async () => false)
        const { store, copy } = chat()
        const copies = store.messagesOf((await copy()).conversation._id)
        expect(copies.find((m) => m.content === 'apart')?.sourcesRead).to.include({ memories: false })
        expect(copies.find((m) => m.content === 'remembered')?.sourcesRead).to.include({ memories: true })
      })

      it("nothing is copied while its run can't be asked", async () => {
        configureHeldSources(undefined, async () => { throw new Error('journal down') })
        expect(await chat().copy().catch((e: unknown) => e)).to.be.instanceOf(ServiceUnavailableError)
      })
    })

  it("copies nothing while an older answer's run can't be asked whether a memory reached it, and all of it on the next try", async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Old', sessionType: 'chat' })
    store.addMessage(source, { messageType: 'user_query', content: 'q' })
    const last = store.addMessage(source, { messageType: 'bot_response', content: 'a', runId: 'run-old', sourcesRead: { recordIds: [], complete: true } } as never)
    sinon.stub(ChatAnswerClosure, 'deleteMany').resolves({ deletedCount: 0 } as never)
    const copy = () => copySessionUpToMessage(source, String(last._id), String(owner), String(orgId), { sessionType: 'chat' })
    try {
      configureHeldSources(undefined, async () => { throw new Error('journal down') })
      const refused = await copy().catch((e: unknown) => e)
      expect(refused).to.be.instanceOf(ServiceUnavailableError)
      expect((refused as Error).message).to.equal('This conversation cannot be copied right now. Please try again in a moment.')
      expect(store.sessions.map((x) => String(x._id)), 'no fork is left').to.deep.equal([String(source._id)])
      configureHeldSources(undefined, async () => false)
      const copies = store.messagesOf((await copy()).conversation._id)
      expect(copies.map((m) => m.content)).to.deep.equal(['q', 'a'])
      expect(copies[1]?.sourcesRead).to.include({ memories: false })
    } finally {
      configureHeldSources(undefined)
    }
  })

  it('a row that read a record and was copied with its tool results before a later page showed the record redacted fails the fork', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Redacted later', sessionType: 'chat' })
    const marked = store.addCitation({
      content: '', chunkIndex: 0, citationType: 'vectordb|document',
      metadata: { origin: 'UPLOAD', mimeType: 'application/pdf', recordId: 'gone-1', orgId: String(orgId), recordName: '', recordDeleted: true },
    })
    sinon.stub(Citation, 'find').callsFake(((filter: { _id: { $in: unknown[] } }) => {
      const ids = filter._id.$in.map(String)
      return new FakeQuery(() => store.citations.filter((c) => ids.includes(String(c._id))).map((c) => c.toObject()))
    }) as never)
    const parts = [{ type: 'tool', toolName: 'search', resultPreview: 'deleted record preview' }]
    store.addMessage(source, { messageType: 'user_query', content: 'q' })
    // A full first page of answers that read the record and cite nothing: no redacted citation is seen yet.
    for (let i = 0; i < FORK_COPY_BATCH_SIZE; i++) {
      store.addMessage(source, { messageType: 'bot_response', content: `read it ${i}`, parts, sourcesRead: { recordIds: ['gone-1'] } })
    }
    // A later page links the record's redacted citation.
    const last = store.addMessage(source, { messageType: 'bot_response', content: 'cites', citations: [{ citationId: marked._id }] })
    // The failed fork is discarded with its answers' closures, which the in-memory store does not hold.
    sinon.stub(ChatAnswerClosure, 'deleteMany').resolves({ deletedCount: 0 } as never)

    let failure: unknown
    try {
      await copySessionUpToMessage(source, String(last._id), String(owner), String(orgId), { sessionType: 'chat' })
    } catch (error) {
      failure = error
    }
    expect(failure).to.be.instanceOf(ConflictError)
    // No fork is left: the half-made one is discarded.
    expect(store.sessions.map((x) => String(x._id))).to.deep.equal([String(source._id)])
  })

  it('leaves behind another person’s answer from before labels that the forker reads through the view the chat had then', async () => {
    // That view is for the chat it was shared in; a fork takes no copy of it.
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const reader = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] })
    store.addMessage(source, { messageType: 'user_query', content: 'What does the board say?', authorUserId: owner })
    const theirs = store.addMessage(source, { messageType: 'bot_response', content: 'The board says 42.', requestedBy: owner })

    const result = await copySessionUpToMessage(source, String(theirs._id), String(reader), String(orgId), { sessionType: 'chat' })

    // Its question is another person's and goes only with an answer of its turn: it stays behind too.
    const forked = store.messagesOf(result.conversation._id).map((m) => m.content)
    expect(forked).to.deep.equal([])
  })

  it("a chat handed over: the owner's copy has their own turns, and of an earlier owner's only what the reader check shows them", async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: false })
    // No row names anyone: the first two are from before the hand-over.
    store.addMessage(source, { messageType: 'user_query', content: 'What is the code?' })
    const before = store.addMessage(source, { messageType: 'bot_response', content: 'It is HERON-1.' })
    store.addMessage(source, { messageType: 'user_query', content: 'And the other?' })
    const last = store.addMessage(source, { messageType: 'bot_response', content: 'It is OSPREY-2.' })
    sinon.stub(handOvers, 'handedOverChats').resolves(
      new Map([[String(source._id), { ownerId: String(owner), handedOver: [{ from: String(oid()), seq: (before as { seq: number }).seq }] }]]),
    )

    const result = await copySessionUpToMessage(source, String(last._id), String(owner), String(orgId), { sessionType: 'chat' })

    const forked = store.messagesOf(result.conversation._id).map((m) => m.content)
    expect(forked).to.deep.equal(['And the other?', 'It is OSPREY-2.'])
  })

  it("a chat handed over: an earlier owner's answer the reader check shows is copied as that person's", async () => {
    configureVisibility({
      labelRule: async () => true,
      readable: async (_who, ids) => ({ readable: new Set(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
    })
    try {
      const store = new InMemoryChatStore()
      store.install()
      const orgId = oid()
      const owner = oid()
      const first = String(oid())
      const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: false })
      const ver = String(oid())
      const content = 'It is HERON-1.'
      const parts = [{ type: 'text', content }]
      const direct = { records: ['rec-R'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
      store.addMessage(source, { messageType: 'user_query', content: 'What is the code?' })
      const before = store.addMessage(source, {
        messageType: 'bot_response',
        content,
        parts,
        labelVer: ver,
        provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct, parents: [], complete: true, tagset: 1, pub: false },
      } as never)
      sinon.stub(handOvers, 'handedOverChats').resolves(
        new Map([[String(source._id), { ownerId: String(owner), handedOver: [{ from: first, seq: (before as { seq: number }).seq }] }]]),
      )

      const result = await copySessionUpToMessage(source, String(before._id), String(owner), String(orgId), { sessionType: 'chat' })

      // A search of the owner's own words goes by who a row names (`findContentCandidates`).
      const copied = store.messagesOf(result.conversation._id) as unknown as Array<{ messageType: string; requestedBy?: unknown }>
      expect(copied.map((m) => [m.messageType, String(m.requestedBy)])).to.deep.equal([
        ['user_query', first],
        ['bot_response', first],
      ])
    } finally {
      resetVisibility()
    }
  })

  it("the owner's fork never copies what a collaborator picked on a card when their answer names them only by sender", async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const bob = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] })
    store.addMessage(source, { messageType: 'user_query', content: 'Which deck leads?', authorUserId: owner })
    store.addMessage(source, { messageType: 'bot_response', content: 'Pick one.', requestedBy: owner })
    // A collaborator's turn as the harness stores it: by `senderId` alone.
    const picks = store.addMessage(source, { messageType: 'user_query', content: 'User selections:\n1. "Which deck?" → CANARY-BOARD', senderId: bob })

    const result = await copySessionUpToMessage(source, String(picks._id), String(owner), String(orgId), { sessionType: 'chat' })

    const forked = store.messagesOf(result.conversation._id).map((m) => m.content)
    expect(forked).to.have.length(3)
    expect(JSON.stringify(forked)).to.not.include('CANARY-BOARD')
    // The fork keeps only the stub of another person's turn; the row the fork judged is withheld before that too.
    expect(forked[2]).to.equal('[A turn by another participant in this shared conversation is not shown to you.]')
  })

  it("a copied answer keeps its label, bound to the copy's own version and text", async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Q', sessionType: 'chat' })
    store.addMessage(source, { messageType: 'user_query', content: 'What does R say?' })
    const direct = { records: ['rec-R'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
    const content = 'R says revenue grew.'
    const parts = [{ type: 'text', content }]
    const ver = String(oid())
    const label = { v: 5, ver, contentHash: labelContentHash(content, parts), direct, parents: [], complete: true, tagset: 1, pub: false }
    const at = store.addMessage(source, { messageType: 'bot_response', content, parts, labelVer: ver, provenance: label, consent: { by: owner, ver, scope: 'everyone' } } as never)

    const result = await copySessionUpToMessage(source, String(at._id), String(owner), String(orgId), { sessionType: 'chat' })

    const copy = store.messagesOf(result.conversation._id)[1] as unknown as Record<string, any>
    expect(copy.labelVer).to.be.a('string').and.not.equal(ver)
    expect(copy.provenance).to.deep.include({ ver: copy.labelVer, direct })
    expect(labelStateOf(copy as never)).to.equal('ok')
    expect(copy).to.not.have.property('consent')
  })

  describe("what reached the forker's own answer through the room's share stays behind", () => {
    afterEach(() => resetVisibility())

    it('the forker\'s answer built on an answer shared with the room is not copied: in the fork no share of the room reaches it', async () => {
      // Bob opens no record, so Dana's answer reaches him only through her share with the room.
      configureVisibility({
        labelRule: async () => true,
        readable: async (_who, ids) => ({ readable: new Set<string>(), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
      })
      const store = new InMemoryChatStore()
      store.install()
      const orgId = oid()
      const dana = oid()
      const bob = oid()
      const source = store.addSession({ orgId, userId: dana, initiator: dana, title: 'Room', sessionType: 'chat', isShared: true })
      const direct = (records: string[]) => ({ records, vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] })
      const labelled = (content: string, labelDirect: Record<string, unknown>, parents: unknown[]) => {
        const ver = String(oid())
        const parts = [{ type: 'text', content }]
        return { content, parts, labelVer: ver, provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct: labelDirect, parents, complete: true, tagset: 1, pub: false } }
      }
      store.addMessage(source, { messageType: 'user_query', content: 'What does R say?', authorUserId: dana })
      const danas = labelled('R says revenue grew.', direct(['rec-R']), [])
      const shared = store.addMessage(source, { messageType: 'bot_response', requestedBy: dana, ...danas, consent: { by: dana, ver: danas.labelVer, scope: 'everyone' } } as never)
      store.addMessage(source, { messageType: 'user_query', content: 'Summarise that for the team.', authorUserId: bob })
      const bobs = store.addMessage(source, {
        messageType: 'bot_response',
        requestedBy: bob,
        ...labelled('Revenue grew.', direct([]), [{ id: String(shared._id), ver: danas.labelVer, mode: 'text' }]),
      } as never)

      const result = await copySessionUpToMessage(source, String(bobs._id), String(bob), String(orgId), { sessionType: 'chat' })

      // The forker's own question is copied; the other person's goes only with its answer, which stays behind.
      const copied = store.messagesOf(result.conversation._id)
      expect(copied.map((m) => m.messageType)).to.deep.equal(['user_query'])
      expect(result.messageCount).to.equal(1)
    })

    it('decided by the closures the row writer kept: a new process forks from them and leaves the same answers behind', async () => {
      const rows = new Map<string, Row>()
      const kept = memoryClosureStore(rows)
      // Bob opens no record, so Dana's answer reaches him only through her share with the room.
      const deps = {
        labelRule: async () => true,
        readable: async (_who: unknown, ids: readonly string[]) => ({ readable: new Set<string>(), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
        closures: kept,
      }
      configureVisibility(deps)
      const store = new InMemoryChatStore()
      store.install()
      const orgId = oid()
      const dana = oid()
      const bob = oid()
      const source = store.addSession({ orgId, userId: dana, initiator: dana, title: 'Room', sessionType: 'chat', isShared: true })
      const direct = (records: string[]) => ({ records, vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] })
      const labelled = (content: string, labelDirect: Record<string, unknown>, parents: unknown[]) => {
        const ver = String(oid())
        const parts = [{ type: 'text', content }]
        return { content, parts, labelVer: ver, provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct: labelDirect, parents, complete: true, tagset: 1, pub: false } }
      }
      store.addMessage(source, { messageType: 'user_query', content: 'What does R say?', authorUserId: dana })
      const danas = labelled('R says revenue grew.', direct(['rec-R']), [])
      const shared = store.addMessage(source, { messageType: 'bot_response', requestedBy: dana, ...danas, consent: { by: dana, ver: danas.labelVer, scope: 'everyone' } } as never)
      store.addMessage(source, { messageType: 'user_query', content: 'Summarise that for the team.', authorUserId: bob })
      const bobs = store.addMessage(source, {
        messageType: 'bot_response',
        requestedBy: bob,
        ...labelled('Revenue grew.', direct([]), [{ id: String(shared._id), ver: danas.labelVer, mode: 'text' }]),
      } as never)
      for (const m of store.messagesOf(source._id)) rows.set(String(m._id), m as unknown as Row)
      // As the row writer keeps them: Bob's closure holds Dana's answer as a share to check.
      await rememberAnswerClosures(String(orgId), [shared, bobs] as unknown as ReaderRow[])
      expect(kept.counts.kept).to.equal(2)
      resetVisibility()
      configureVisibility(deps)
      const gets = kept.counts.gets

      const result = await copySessionUpToMessage(source, String(bobs._id), String(bob), String(orgId), { sessionType: 'chat' })

      expect(store.messagesOf(result.conversation._id).map((m) => m.messageType)).to.deep.equal(['user_query'])
      expect(kept.counts.gets, 'the fork read the kept closures').to.be.greaterThan(gets)
      expect(kept.counts.kept, 'and made none again').to.equal(2)
    })
  })

  describe('an answer about a file uploaded to the chat is copied only if the fork can show it to the forker', () => {
    afterEach(() => resetVisibility())

    // Bob's answer read the file he uploaded to the room, so its label names the room. In a fork the room is
    // another chat: the fork shows the answer only to someone who may read the room.
    const world = (mayRead: (userId: string, chatId: string) => boolean | undefined) => {
      const asked: string[] = []
      configureVisibility({
        labelRule: async () => true,
        readable: async (_who, ids) => ({ readable: new Set<string>(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
        canReadConversation: async (who, chatId) => {
          asked.push(`${who.userId}:${chatId}`)
          return mayRead(who.userId, chatId)
        },
      })
      const store = new InMemoryChatStore()
      store.install()
      const orgId = oid()
      const dana = oid()
      const bob = oid()
      const room = store.addSession({ orgId, userId: dana, initiator: dana, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] })
      store.addMessage(room, { messageType: 'user_query', content: 'What does my file say?', authorUserId: bob })
      const content = 'The file says the launch is in May.'
      const parts = [{ type: 'text', content }]
      const ver = String(oid())
      const direct = { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [{ conversationId: String(room._id), recordId: 'rec-upload' }], projects: [], marks: [] }
      const answer = store.addMessage(room, {
        messageType: 'bot_response',
        requestedBy: bob,
        content,
        parts,
        labelVer: ver,
        provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct, parents: [], complete: true, tagset: 1, pub: false },
      } as never)
      const fork = async () => {
        const result = await copySessionUpToMessage(room, String(answer._id), String(dana), String(orgId), { sessionType: 'chat' })
        const rows = store.messagesOf(result.conversation._id) as unknown as ReaderRow[]
        const verdicts = await visibleRows({ userId: String(dana), orgId: String(orgId), member: true }, store.session(result.conversation._id) as never, rows, { member: true })
        return { rows, shown: rows.map((r) => verdicts.get(String(r._id))?.verdict) }
      }
      return { fork, asked, dana: String(dana), room: String(room._id) }
    }

    it('is copied, and shown in the fork, when the forker may read the chat the file was uploaded to', async () => {
      const w = world((userId, chatId) => userId === w.dana && chatId === w.room)

      const { rows, shown } = await w.fork()

      expect(rows.map((r) => r.messageType)).to.deep.equal(['user_query', 'bot_response'])
      expect(shown).to.deep.equal(['visible', 'visible'])
      expect(w.asked, 'the fork asked as the fork reads it').to.include(`${w.dana}:${w.room}`)
    })

    it('stays behind when whether the forker may read that chat cannot be said: the fork would only hide it', async () => {
      const w = world(() => undefined)

      const { rows, shown } = await w.fork()

      // The question is the uploader's, not the forker's: it goes only with its answer.
      expect(rows.map((r) => r.messageType)).to.deep.equal([])
      expect(shown).to.deep.equal([])
    })

    it('stays behind when the forker may not read that chat', async () => {
      const w = world(() => false)

      const { rows } = await w.fork()

      expect(rows.map((r) => r.messageType)).to.deep.equal([])
    })
  })

  describe('the people a turn was filtered to', () => {
    afterEach(() => resetVisibility())
    const PEOPLE = [{ roles: ['author'], ids: ['person-1'], labels: ['Priya Shah'] }]
    const applied = () => ({ people: PEOPLE, apps: [{ id: 'app-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }], records: [] })

    /** `opens`: the sources the forker can open; null when that can't be checked. */
    const forkOf = async (forker: 'owner' | 'other', opens: string[] | null = ['app-1'], handedOver = false, copied = false) => {
      const store = new InMemoryChatStore()
      store.install()
      const orgId = oid()
      const owner = oid()
      const other = oid()
      const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Shared', sessionType: 'chat' })
      // Sent by the owner (no sender stored), as the owner's first question.
      configureVisibility({
        labelRule: async () => true,
        readable: async (_who, ids) => ({ readable: new Set(opens ?? []), asked: new Set(opens === null ? [] : ids), deleted: new Set<string>(), failed: opens === null, validUntil: Date.now() + 30_000 }),
      })
      store.addMessage(source, { messageType: 'user_query', content: 'Q', appliedFilters: applied(), copied } as any)
      // Answered, with an answer the owner shared: a fork leaves out another person's question that has no answer.
      const content = 'A'
      const parts = [{ type: 'text', content }]
      const ver = String(oid())
      const direct = { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
      const last = store.addMessage(source, {
        messageType: 'bot_response', ...(!copied && { requestedBy: owner }), copied, content, parts, labelVer: ver,
        provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct, parents: [], complete: true, tagset: 1, pub: false },
        consent: { by: owner, ver, scope: 'everyone' },
      } as never)
      if (handedOver)
        sinon.stub(handOvers, 'handedOverChats').resolves(
          new Map([[String(source._id), { ownerId: String(owner), handedOver: [{ from: String(other), seq: (last as { seq: number }).seq }] }]]),
        )
      const result = await copySessionUpToMessage(
        source as unknown as TurnSession,
        String(last._id),
        String(forker === 'owner' ? owner : other),
        String(orgId),
        { sessionType: 'chat' },
      )
      const copies = store.messagesOf(result.conversation._id) as any[]
      // Who said the turn goes with it, for the memory parts registry, whoever copies it.
      // An older copy notes nobody: no hand-over makes it the earlier owner's.
      expect(copies.map((m) => m.metadata?.partAuthorId)).to.deep.equal(copied ? [null, null] : [String(handedOver ? other : owner), String(owner)])
      return copies[0]
    }

    for (const handedOver of [false, true])
      it(`an older copy that notes nobody is credited to nobody when it is copied on${handedOver ? ', in a chat that was handed over' : ''}`, async () => {
        expect((await forkOf('owner', ['app-1'], handedOver, true)).content).to.equal('Q')
      })

    it('the asker forks and keeps their people and place chips', async () => {
      const copy = await forkOf('owner')
      expect(copy.appliedFilters.people).to.deep.equal(PEOPLE)
      expect(copy.appliedFilters.apps).to.deep.equal(applied().apps)
    })

    it('someone who did not ask forks and gets no people, but keeps the place chips', async () => {
      const copy = await forkOf('other')
      expect(copy.appliedFilters).to.not.have.property('people')
      expect(copy.authorUserId, 'names nobody as its author to a reader').to.equal(undefined)
      expect(JSON.stringify(copy)).to.not.contain('Priya Shah')
      expect(copy.appliedFilters.apps).to.deep.equal(applied().apps)
    })

    for (const [form, forker, handedOver] of [['someone who did not ask', 'other', false], ['the owner, of a question from before the chat was theirs,', 'owner', true]] as const) {
      for (const [when, opens] of [["one they can't open", []], ['one whose access could not be checked', null]] as const) {
        it(`${form} forks and gets neither name nor id of ${when}`, async () => {
          const copy = await forkOf(forker, opens as string[] | null, handedOver)
          expect(copy.content).to.equal('Q')
          expect(copy.appliedFilters.apps).to.have.length(1)
          expect(copy.appliedFilters.apps[0]).to.include({ redacted: true, name: 'Restricted source' })
          expect(JSON.stringify(copy)).to.not.contain('app-1').and.not.contain('Drive').and.not.contain('Priya Shah')
        })
      }
    }

    it('a source named in the words of the question reads in the copy as the views give it to the forker', async () => {
      const asked: string[] = []
      useConversationExtensions({
        views: {
          ...conversationExtensions().views,
          viewSources: async (rows, reader) => {
            asked.push(reader.userId)
            return rows.map((row) => ((row as { content?: string }).content === 'Q' ? { ...row, content: 'as shown' } : row))
          },
        },
      })
      try {
        expect((await forkOf('other')).content).to.equal('as shown')
        expect(asked).to.have.length(1)
      } finally {
        useConversationExtensions(undefined)
      }
    })

    it("the asker keeps a source they picked and can't open any more", async () => {
      expect((await forkOf('owner', [])).appliedFilters.apps).to.deep.equal(applied().apps)
    })
  })

  it('rejects a message that does not belong to the source session', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({
      orgId,
      userId: owner,
      initiator: owner,
      title: 'A',
      sessionType: 'chat',
    })
    store.addMessage(source, { messageType: 'user_query', content: 'Hello' })

    try {
      await copySessionUpToMessage(
        source,
        String(oid()),
        String(owner),
        String(orgId),
        { sessionType: 'chat' },
      )
      expect.fail('expected NotFoundError')
    } catch (error) {
      expect((error as { statusCode?: number }).statusCode).to.equal(404)
    }
    expect(store.sessions).to.have.length(1)
  })

  const seed = (store: InMemoryChatStore, count: number, extra: Record<string, unknown> = {}) => {
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({
      orgId,
      userId: owner,
      initiator: owner,
      title: 'Long thread',
      sessionType: 'chat',
      ...extra,
    })
    const rows = Array.from({ length: count }, (_, i) =>
      store.addMessage(source, { messageType: i % 2 ? 'bot_response' : 'user_query', content: `m${i + 1}` }),
    )
    return { source, rows, owner, orgId }
  }

  it('copies a thread longer than one batch in order and stops at the fork point', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const total = FORK_COPY_BATCH_SIZE * 2 + 30
    const { source, rows, owner, orgId } = seed(store, total + 10)
    const at = rows[total - 1]!

    const result = await copySessionUpToMessage(source, String(at._id), String(owner), String(orgId), {
      sessionType: 'chat',
    })

    expect(result.messageCount).to.equal(total)
    const copied = store.messagesOf(result.conversation._id)
    expect(copied.map((m) => m.content)).to.deep.equal(Array.from({ length: total }, (_, i) => `m${i + 1}`))
    expect(copied.map((m) => m.seq)).to.deep.equal(Array.from({ length: total }, (_, i) => i + 1))
  })

  it('removes the new session and what it already copied when the copy fails without a transaction', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const { source, rows, owner, orgId } = seed(store, FORK_COPY_BATCH_SIZE + 5)
    ;(ChatSessionMessage.insertMany as unknown as sinon.SinonStub).onSecondCall().rejects(new InternalServerError('disk full'))
    // Discarding the fork also drops its answers' closures, which the in-memory store does not hold.
    sinon.stub(ChatAnswerClosure, 'deleteMany').resolves({ deletedCount: 0 } as never)
    // The harness already stubs these writes; read its stubs rather than wrapping them again.
    const deleteMessages = ChatSessionMessage.deleteMany as unknown as sinon.SinonStub
    const deleteSession = ChatSession.deleteOne as unknown as sinon.SinonStub
    deleteMessages.resetHistory()
    deleteSession.resetHistory()

    try {
      await copySessionUpToMessage(source, String(rows[rows.length - 1]!._id), String(owner), String(orgId), {
        sessionType: 'chat',
      })
      expect.fail('expected the copy to fail')
    } catch (error) {
      expect((error as Error).message).to.equal('disk full')
    }

    expect(deleteMessages.calledOnce).to.equal(true)
    expect(deleteSession.calledOnce).to.equal(true)
    const forkId = (deleteSession.firstCall.args[0] as { _id: Types.ObjectId })._id
    expect(String((deleteMessages.firstCall.args[0] as { sessionId: Types.ObjectId }).sessionId)).to.equal(String(forkId))
  })

  it('leaves the rollback to the transaction when one is passed', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const { source, rows, owner, orgId } = seed(store, 3)
    ;(ChatSessionMessage.insertMany as unknown as sinon.SinonStub).onFirstCall().rejects(new Error('boom'))
    // The harness already stubs these writes; read its stubs rather than wrapping them again.
    const deleteMessages = ChatSessionMessage.deleteMany as unknown as sinon.SinonStub
    const deleteSession = ChatSession.deleteOne as unknown as sinon.SinonStub
    deleteMessages.resetHistory()
    deleteSession.resetHistory()

    try {
      await copySessionUpToMessage(
        source,
        String(rows[2]!._id),
        String(owner),
        String(orgId),
        { sessionType: 'chat' },
        fakeReplicaSetSession() as never,
      )
      expect.fail('expected the copy to fail')
    } catch (error) {
      expect((error as Error).message).to.equal('boom')
    }
    expect(deleteMessages.called).to.equal(false)
    expect(deleteSession.called).to.equal(false)
  })

  it('links the fork to a project only when the caller passes one', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const projectId = oid()
    const { source, rows, owner, orgId } = seed(store, 2, { projectId })
    const target = String(rows[1]!._id)

    const kept = await copySessionUpToMessage(source, target, String(owner), String(orgId), { sessionType: 'chat', projectId: String(projectId) })
    expect(String(kept.conversation.projectId)).to.equal(String(projectId))
    expect(kept.conversation.projectVisibility).to.equal('private')

    const dropped = await copySessionUpToMessage(source, target, String(owner), String(orgId), { sessionType: 'chat' })
    expect(dropped.conversation.projectId).to.equal(undefined)
  })

  describe("another person's turn in a Compare branch reads as the page shows it to the caller", () => {
    afterEach(() => {
      resetVisibility()
      sinon.restore()
    })
    const CANARY = 'The code is CANARY-HERON-1.'

    /**
     * The rows of a branch made at the owner's last question. Its first turn is another person's: a member's while the
     * chat was shared, or that of whoever had the chat before (whose rows name nobody). Their answer read `rec-R` and
     * cites nothing. `opens`: what the caller can open; null when that can't be checked.
     */
    const branchOf = async (whose: 'member' | 'earlier owner', opens: string[] | null) => {
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
        if (opens === null) return { statusCode: 503, data: {} } as any
        const { recordIds } = JSON.parse(this.body) as { recordIds: string[] }
        return { statusCode: 200, data: { accessible: recordIds.filter((id) => opens.includes(id)), accessibleUrls: [], unmatchedUrls: [], names: {} } } as any
      })
      configureVisibility({
        appConfig: () => ({ jwtSecret: 'x', scopedJwtSecret: 'y', aiBackend: 'http://query' }) as never,
        readable: async (_who, ids) => ({ readable: new Set(opens ?? []), asked: new Set(opens === null ? [] : ids), deleted: new Set<string>(), failed: opens === null, validUntil: Date.now() + 30_000 }),
      })
      const store = new InMemoryChatStore()
      store.install()
      const orgId = oid()
      const owner = oid()
      const other = oid()
      const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: false })
      const by = (field: 'authorUserId' | 'requestedBy') => (whose === 'member' ? { [field]: other } : {})
      store.addMessage(source, { messageType: 'user_query', content: 'What is the code?', attachments: [{ recordId: 'att-1', recordName: 'plan.pdf' }], referenceData: [{ name: 'Budget 2031', metadata: { recordId: 'ref-1' }, webUrl: 'https://files/budget' }], ...by('authorUserId') } as never)
      store.addMessage(source, { messageType: 'tool_call', content: 'CANARY-HERON-1', ...by('requestedBy') } as never)
      const theirs = store.addMessage(source, {
        messageType: 'bot_response',
        content: CANARY,
        citations: [],
        sourcesRead: { recordIds: ['rec-R'], complete: true },
        ...by('requestedBy'),
      } as never)
      store.addMessage(source, { messageType: 'user_query', content: 'Hello', authorUserId: owner })
      store.addMessage(source, { messageType: 'bot_response', content: 'Hello to you.', requestedBy: owner })
      const question = store.addMessage(source, { messageType: 'user_query', content: 'And now?', authorUserId: owner })
      if (whose === 'earlier owner')
        sinon.stub(handOvers, 'handedOverChats').resolves(
          new Map([[String(source._id), { ownerId: String(owner), handedOver: [{ from: String(other), seq: (theirs as { seq: number }).seq }] }]]),
        )
      const result = await asRequestUser({ orgId: String(orgId) }, () =>
        createCompareBranch(source as unknown as ChatSessionDto, { _id: String(question._id), seq: (question as { seq: number }).seq }, String(owner), String(orgId)),
      )
      return { rows: store.messagesOf(result.conversation._id) as any[], count: result.messageCount }
    }

    for (const whose of ['member', 'earlier owner'] as const) {
      const name = whose === 'member' ? 'a member' : 'an earlier owner'
      for (const [when, opens] of [["the caller can't open what it read", []], ['access could not be checked', null]] as const) {
        it(`the answer of ${name} is a placeholder when ${when}`, async () => {
          const { rows, count } = await branchOf(whose, opens as string[] | null)
          expect(JSON.stringify(rows)).to.not.contain('CANARY')
          expect(rows[2].content).to.equal(FOREIGN_TURN_STUB)
          expect(rows[2].foreignTurn).to.equal(true)
          // Every row keeps its place, and the caller's own are whole.
          expect(count).to.equal(5)
          expect(rows.map((m) => m.messageType)).to.deep.equal(['user_query', 'tool_call', 'bot_response', 'user_query', 'bot_response'])
          expect(rows[0].content).to.equal('What is the code?')
          expect(rows[0].attachments ?? []).to.have.length(0)
          expect(rows[0].referenceData).to.have.length(1)
          expect(rows[0].referenceData[0]).to.include({ redacted: true, name: 'Restricted source' })
          expect(JSON.stringify(rows)).to.not.contain('Budget 2031').and.not.contain('ref-1').and.not.contain('files/budget')
          expect(rows.slice(3).map((m) => m.content)).to.deep.equal(['Hello', 'Hello to you.'])
        })
      }

      it(`the answer of ${name} is copied when the caller can open what it read`, async () => {
        const { rows } = await branchOf(whose, ['rec-R', 'att-1', 'ref-1'])
        expect(rows[2].content).to.equal(CANARY)
        expect(rows[0].attachments).to.have.length(1)
        expect(rows[0].referenceData[0].name).to.equal('Budget 2031')
      })
    }
  })

  it('a thread longer than a copy may be is refused before a message of it is read or a branch is made', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const { source, owner, orgId } = seed(store, 1)
    const question = { _id: String(oid()), seq: SESSION_FORK_MAX_MESSAGES + 2 }
    const counted: unknown[] = []
    let read = 0
    /** The store, whose chat has `length` messages before the question. */
    const chatOf = (length: number) =>
      new Proxy(getConversationRepository(), {
        get: (target, prop) => {
          if (prop === 'countMessages')
            return async (...args: unknown[]) => {
              counted.push(args)
              return length
            }
          if (prop === 'listMessages')
            return async () => {
              read += 1
              return []
            }
          const value: unknown = Reflect.get(target, prop, target)
          return typeof value === 'function' ? (value as (...args: unknown[]) => unknown).bind(target) : value
        },
      })
    const branch = (length: number) =>
      asRequestUser({ orgId: String(orgId) }, () =>
        createCompareBranch(source as unknown as ChatSessionDto, question, String(owner), String(orgId), null, chatOf(length)),
      )
    const refused = await branch(SESSION_FORK_MAX_MESSAGES + 1).then(
      () => undefined,
      (error: { statusCode?: number }) => error,
    )
    expect(refused?.statusCode).to.equal(409)
    expect(counted).to.deep.equal([[source._id, String(orgId), { maxSeq: question.seq - 1 }]])
    expect(read).to.equal(0)
    expect(store.sessions).to.have.length(1)

    await branch(SESSION_FORK_MAX_MESSAGES)
    expect(read).to.equal(1)
    expect(store.sessions).to.have.length(2)
  })

  it('each question copied by "continue privately" is viewed with its own sources', async () => {
    const pick = (id: string) => ({ apps: [{ id, name: `Name of ${id}`, nodeType: 'app', connector: 'DRIVE' }] })
    const message = (messageType: 'user_query' | 'bot_response', id?: string) =>
      ({ messageType, content: `about ${id ?? 'nothing'}`, citations: [], foreignTurn: false, fields: id ? { appliedFilters: pick(id) } : {} })
    configureVisibility({
      labelRule: async () => true,
      readable: async (_who, ids) => ({ readable: new Set(['app-open']), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
    })
    // A view that finds each row as stored by its id, as an edition's does.
    useConversationExtensions({
      views: {
        ...conversationExtensions().views,
        viewSources: async (rows, _reader, _ownerOf, stored) => {
          const byId = new Map((stored ?? []).map((row) => [String((row as { _id?: unknown })._id), row]))
          expect(byId.size).to.equal(rows.length)
          return rows.map((row) => ({ ...row, appliedFilters: (byId.get(String((row as { _id?: unknown })._id)) as { appliedFilters?: object }).appliedFilters }))
        },
      },
    })
    try {
      const copied = await sourcesForCopier({ userId: String(oid()), orgId: String(oid()) }, [
        message('user_query', 'app-open'), message('bot_response'), message('user_query', 'app-closed'), message('bot_response'),
      ] as never)
      const apps = copied.map((m) => (m.fields.appliedFilters as { apps?: Array<{ name: string }> } | undefined)?.apps?.[0]?.name)
      expect(apps).to.deep.equal(['Name of app-open', undefined, 'Restricted source', undefined])
      expect(JSON.stringify(copied)).to.not.contain('Name of app-closed')
      for (const m of copied) expect(m).to.not.have.property('_id')
    } finally {
      useConversationExtensions(undefined)
      resetVisibility()
    }
  })

  describe("a view that leaves out one of another person's rows", () => {
    beforeEach(() => {
      configureVisibility({
        labelRule: async () => true,
        readable: async (_who, ids) => ({ readable: new Set(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
      })
      useConversationExtensions({
        views: { ...conversationExtensions().views, viewSources: async (rows) => rows.slice(1) },
      })
      // The failed copy is discarded with its answers' closures, which the in-memory store does not hold.
      sinon.stub(ChatAnswerClosure, 'deleteMany').resolves({ deletedCount: 0 } as never)
    })
    afterEach(() => {
      useConversationExtensions(undefined)
      resetVisibility()
    })
    const refused = (copy: Promise<unknown>) =>
      copy.then(
        () => 'copied',
        (error: unknown) => error,
      )

    /** The owner's chat with a turn of a member, and the owner's next question. */
    const chat = () => {
      const store = new InMemoryChatStore()
      store.install()
      const [orgId, owner, member] = [oid(), oid(), oid()]
      const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat' })
      store.addMessage(source, { messageType: 'user_query', content: 'Q', authorUserId: member } as never)
      const parts = [{ type: 'text', content: 'A' }]
      const ver = String(oid())
      const direct = { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
      const answer = store.addMessage(source, {
        messageType: 'bot_response', requestedBy: member, content: 'A', parts, labelVer: ver,
        provenance: { v: 5, ver, contentHash: labelContentHash('A', parts), direct, parents: [], complete: true, tagset: 1, pub: false },
        consent: { by: member, ver, scope: 'everyone' },
      } as never)
      const question = store.addMessage(source, { messageType: 'user_query', content: 'And now?', authorUserId: owner } as never)
      return { source: source as unknown as ChatSessionDto, answer, question: { _id: String(question._id), seq: (question as { seq: number }).seq }, owner: String(owner), orgId: String(orgId) }
    }

    it('nothing is copied into a branch', async () => {
      const { source, answer, owner, orgId } = chat()
      const append = sinon.spy(getConversationRepository(), 'appendMessages')
      expect(await refused(copySessionUpToMessage(source as unknown as TurnSession, String(answer._id), owner, orgId, { sessionType: 'chat' }))).to.be.instanceOf(InternalServerError)
      expect(append.args.flatMap(([, , rows]) => rows)).to.deep.equal([])
    })

    it('nothing is copied into a Compare branch', async () => {
      const { source, question, owner, orgId } = chat()
      const append = sinon.spy(getConversationRepository(), 'appendMessages')
      expect(await refused(asRequestUser({ orgId }, () => createCompareBranch(source, question, owner, orgId)))).to.be.instanceOf(InternalServerError)
      expect(append.args.flatMap(([, , rows]) => rows)).to.deep.equal([])
    })

    it('nothing is given to "continue privately"', async () => {
      const passed = [{ messageType: 'user_query', content: 'Q', citations: [], foreignTurn: false, fields: {} }]
      expect(await refused(sourcesForCopier({ userId: String(oid()), orgId: String(oid()) }, passed as never))).to.be.instanceOf(InternalServerError)
    })
  })

  describe('a failed run that keeps the answers it gave before a message it then took', () => {
    beforeEach(() => {
      configureVisibility({
        labelRule: async () => true,
        readable: async (_who, ids) => ({ readable: new Set(ids), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
      })
    })
    afterEach(() => resetVisibility())

    const FAILED = 'It stopped.'
    const keptParts = [
      { type: 'text', content: 'The first answer', keptAnswer: true },
      { type: 'user_input', content: 'And the second?', messageSeq: 1 },
      { type: 'text', content: FAILED, isFinal: true },
    ]
    const sourcesRead = { recordIds: ['rec-1'], complete: true }
    /** The owner's chat: a member's failed run, then the owner's own, then the owner's next question. */
    const chat = () => {
      const store = new InMemoryChatStore()
      store.install()
      const [orgId, owner, member] = [oid(), oid(), oid()]
      const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat' })
      const failedRunOf = (who: typeof owner) => {
        store.addMessage(source, { messageType: 'user_query', content: 'Q', authorUserId: who } as never)
        const ver = String(oid())
        const direct = { records: ['rec-1'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
        store.addMessage(source, {
          messageType: 'error', requestedBy: who, content: FAILED, parts: keptParts, sourcesRead, labelVer: ver,
          provenance: { v: 5, ver, contentHash: labelContentHash(FAILED, keptParts), direct, parents: [], complete: true, tagset: 1, pub: false },
        } as never)
      }
      failedRunOf(member)
      failedRunOf(owner)
      const question = store.addMessage(source, { messageType: 'user_query', content: 'And now?', authorUserId: owner } as never)
      return { store, source: source as unknown as ChatSessionDto, question: { _id: String(question._id), seq: (question as { seq: number }).seq }, owner: String(owner), orgId: String(orgId) }
    }
    const failuresIn = (store: InMemoryChatStore, sessionId: string) =>
      store.messagesOf(sessionId).filter((m) => m.messageType === 'error') as unknown as Array<{ parts?: object[]; sourcesRead?: object }>

    it("a branch: the owner's own row keeps them with what its run read, another person's keeps only that it failed", async () => {
      const { store, source, question, owner, orgId } = chat()
      const { conversation } = await copySessionUpToMessage(source as unknown as TurnSession, question._id, owner, orgId, { sessionType: 'chat' })
      const [theirs, own, ...more] = failuresIn(store, String(conversation._id))
      expect(more).to.deep.equal([])
      expect(theirs?.parts).to.deep.equal([{ type: 'text', content: FAILED, isFinal: true }])
      expect(own?.parts).to.deep.equal(keptParts)
      expect(own?.sourcesRead).to.deep.equal({ ...sourcesRead, memories: false })
    })

    it("a Compare branch: the owner's own row the same, another person's is a placeholder", async () => {
      const { store, source, question, owner, orgId } = chat()
      const { conversation } = await asRequestUser({ orgId }, () => createCompareBranch(source, question, owner, orgId))
      const rows = store.messagesOf(conversation._id)
      expect(rows).to.have.length(4)
      const [theirs, own] = failuresIn(store, conversation._id)
      expect(theirs).to.include({ foreignTurn: true })
      expect(JSON.stringify(theirs)).to.not.contain('first answer').and.to.not.contain('the second')
      expect(own?.parts).to.deep.equal(keptParts)
      expect(own?.sourcesRead).to.deep.equal(sourcesRead)
    })
  })

  it('a source a view already closed is worded in the copy like any closed one, and keeps its kind', async () => {
    configureVisibility({
      labelRule: async () => true,
      readable: async (_who, ids) => ({ readable: new Set<string>(), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
    })
    const before = conversationExtensions()
    const closed = { redacted: true, reason: 'no_access', nodeType: 'folder' }
    useConversationExtensions({
      ...before,
      views: { ...before.views, viewSources: async (rows) => rows.map((row) => ({ ...row, appliedFilters: { apps: [], records: [closed] } })) },
    })
    try {
      const [copied] = await sourcesForCopier({ userId: String(oid()), orgId: String(oid()) }, [
        { messageType: 'user_query', content: 'q', citations: [], foreignTurn: false, fields: { appliedFilters: { apps: [], records: [{ id: 'f-1', name: 'Layoffs', nodeType: 'folder' }] } } },
      ] as never)
      expect(copied!.fields.appliedFilters).to.deep.equal({ apps: [], records: [{ ...closed, name: 'Restricted source' }] })
    } finally {
      useConversationExtensions(before)
      resetVisibility()
    }
  })

  describe('resolveForkProjectId', () => {
    const chatIn = (projectId?: Types.ObjectId) => ({ projectId }) as never

    it('is undefined for a chat outside any project, without asking the project service', async () => {
      const assert = sinon.stub(ProjectService, 'assertAccess')
      expect(await resolveForkProjectId(chatIn(), 'org', 'user')).to.equal(undefined)
      expect(assert.called).to.equal(false)
    })

    it('returns the project while the caller still has viewer access', async () => {
      const projectId = oid()
      const assert = sinon.stub(ProjectService, 'assertAccess').resolves({} as never)
      expect(String(await resolveForkProjectId(chatIn(projectId), 'org', 'user'))).to.equal(String(projectId))
      expect(assert.firstCall.args.map(String)).to.deep.equal(['org', 'user', String(projectId), 'viewer'])
    })

    it("never puts an agent chat's fork in a project, without asking the project service", async () => {
      const projectId = oid()
      const assert = sinon.stub(ProjectService, 'assertAccess').resolves({} as never)
      const agentChat = { projectId, sessionType: 'agent' as const }
      // The source is an agent chat still in a project the caller can see.
      expect(agentChat.projectId).to.equal(projectId)
      expect(await resolveForkProjectId(agentChat, 'org', 'user')).to.equal(undefined)
      expect(assert.called).to.equal(false)
      // A plain chat in the same project keeps it.
      expect(String(await resolveForkProjectId({ projectId, sessionType: 'chat' }, 'org', 'user'))).to.equal(String(projectId))
    })

    it('drops the project once the caller cannot see it', async () => {
      const stub = sinon.stub(ProjectService, 'assertAccess')
      stub.onFirstCall().rejects(new NotFoundError('Project not found'))
      stub.onSecondCall().rejects(new ForbiddenError('no'))
      expect(await resolveForkProjectId(chatIn(oid()), 'org', 'user')).to.equal(undefined)
      expect(await resolveForkProjectId(chatIn(oid()), 'org', 'user')).to.equal(undefined)
    })

    it('does not hide an unexpected failure as a lost project', async () => {
      sinon.stub(ProjectService, 'assertAccess').rejects(new Error('db down'))
      try {
        await resolveForkProjectId(chatIn(oid()), 'org', 'user')
        expect.fail('expected the error to surface')
      } catch (error) {
        expect((error as Error).message).to.equal('db down')
      }
    })
  })

  describe('pending tool approvals in a fork', () => {
    const waiting = { type: 'tool_call', toolCallId: 'c1', status: 'awaiting_approval', approval: { approvalId: 'ap-1' } } as never

    it('settles a waiting call as expired, the way the original does when the window runs out', () => {
      const [part] = expirePendingApprovals([waiting])!
      expect(part).to.deep.include({ status: 'blocked', approvalAnswer: 'expired', resultPreview: 'The approval request expired.' })
      expect((part as { approval: unknown }).approval).to.deep.equal({ approvalId: 'ap-1' })
    })

    it('reaches a call a sub-agent asked for, at any depth', () => {
      const parts = [{ type: 'sub_agent', runId: 'r', parts: [{ type: 'sub_agent', runId: 'r2', parts: [waiting] }] }] as never
      const inner = (expirePendingApprovals(parts)![0] as any).parts[0].parts[0]
      expect(inner.approvalAnswer).to.equal('expired')
    })

    it('leaves answered calls, other calls and other parts alone, and returns the same objects', () => {
      const answered = { type: 'tool_call', status: 'blocked', approvalAnswer: 'declined' } as never
      const running = { type: 'tool_call', status: 'running' } as never
      const text = { type: 'text', content: 'hi' } as never
      const nested = { type: 'sub_agent', parts: [answered, text] } as never
      const out = expirePendingApprovals([answered, running, text, nested])!
      expect(out[0]).to.equal(answered)
      expect(out[1]).to.equal(running)
      expect(out[2]).to.equal(text)
      expect(out[3]).to.equal(nested)
      expect(expirePendingApprovals(undefined)).to.equal(undefined)
    })

    it('does not touch the part it was given', () => {
      const original = { type: 'tool_call', status: 'awaiting_approval' } as never
      expirePendingApprovals([original])
      expect((original as { status: string }).status).to.equal('awaiting_approval')
      expect((original as { approvalAnswer?: string }).approvalAnswer).to.equal(undefined)
    })

    it('expires the copy and leaves the original message waiting', async () => {
      const store = new InMemoryChatStore()
      store.install()
      const { source, rows, owner, orgId } = seed(store, 2)
      ;(rows[1] as any).set('parts', [waiting])

      const result = await copySessionUpToMessage(source, String(rows[1]!._id), String(owner), String(orgId), { sessionType: 'chat' })

      const copied = store.messagesOf(result.conversation._id)[1] as any
      expect(copied.parts[0].approvalAnswer).to.equal('expired')
      const original = store.messagesOf(source._id)[1] as any
      expect(original.parts[0].status).to.equal('awaiting_approval')
      expect(original.parts[0].approvalAnswer).to.equal(undefined)
    })
  })
})

describe('copySessionUpToMessage with artifacts', () => {
  afterEach(() => {
    sinon.restore()
  })

  const card = (version: number) =>
    `::artifact[report.md](record:old){text/markdown|doc-old|old|DOCUMENT|${version}}`
  const copied = {
    sourceArtifactId: 'old',
    sourceDocumentId: 'doc-old',
    artifactId: 'new',
    documentId: 'doc-new',
    versions: [
      { from: 1, to: 1 },
      { from: 2, to: 2 },
    ],
  }

  const seedWithArtifacts = (store: InMemoryChatStore) => {
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Report', sessionType: 'chat' })
    store.addMessage(source, { messageType: 'user_query', content: 'write a report' })
    store.addMessage(source, {
      messageType: 'bot_response',
      content: `Done\n\n${card(1)}`,
      parts: [{ type: 'tool_call', toolCallId: 'c1', args: '{"artifact_id":"old"}', resultPreview: 'saved old' }],
    })
    store.addMessage(source, { messageType: 'user_query', content: 'edit it' })
    const forkPoint = store.addMessage(source, { messageType: 'bot_response', content: `Edited\n\n${card(2)}` })
    store.addMessage(source, { messageType: 'user_query', content: 'edit again' })
    store.addMessage(source, { messageType: 'bot_response', content: `Edited again\n\n${card(3)}` })
    return { source, forkPoint, owner, orgId }
  }

  // The two steps runFork takes: copy first, outside any transaction, then write the chat.
  const fork = async (
    { source, forkPoint, owner, orgId }: ReturnType<typeof seedWithArtifacts>,
    copyArtifacts: sinon.SinonStub,
  ) => {
    const artifacts = await copyArtifactsForFork(
      source,
      String(forkPoint._id),
      new Types.ObjectId().toHexString(),
      copyArtifacts as never,
    )
    return copySessionUpToMessage(
      source,
      String(forkPoint._id),
      String(owner),
      String(orgId),
      { sessionType: 'chat' },
      null,
      artifacts,
    )
  }

  it('copies each artifact up to the fork point and points the copied messages at the copies', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const seeded = seedWithArtifacts(store)
    const copyArtifacts = sinon.stub().resolves({ copies: [copied], failed: [] })

    const result = await fork(seeded, copyArtifacts)

    expect(copyArtifacts.calledOnce).to.equal(true)
    expect(copyArtifacts.firstCall.args[0]).to.equal(String(result.conversation._id))
    expect(copyArtifacts.firstCall.args[1]).to.deep.equal([{ artifactId: 'old', upToVersion: 2 }])

    const rows = store.messagesOf(result.conversation._id) as any[]
    expect(rows).to.have.length(4)
    expect(rows[1].content).to.equal('Done\n\n::artifact[report.md](record:new){text/markdown|doc-new|new|DOCUMENT|1}')
    expect(rows[3].content).to.equal('Edited\n\n::artifact[report.md](record:new){text/markdown|doc-new|new|DOCUMENT|2}')
    expect(rows[1].parts[0].args).to.equal('{"artifact_id":"new"}')
    expect(rows[1].parts[0].resultPreview).to.equal('saved new')
  })

  it('leaves the original conversation pointing at its own artifact', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const seeded = seedWithArtifacts(store)

    await fork(seeded, sinon.stub().resolves({ copies: [copied], failed: [] }))

    const original = store.messagesOf(seeded.source._id) as any[]
    expect(original).to.have.length(6)
    expect(original[1].content).to.contain('record:old')
    expect(original[1].parts[0].args).to.equal('{"artifact_id":"old"}')
    expect(original[5].content).to.equal(`Edited again\n\n${card(3)}`)
  })

  it('does not ask for a copy when no copied message shows an artifact', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Plain', sessionType: 'chat' })
    const first = store.addMessage(source, { messageType: 'bot_response', content: 'hello' })
    store.addMessage(source, { messageType: 'bot_response', content: card(1) })
    const copyArtifacts = sinon.stub()

    await fork({ source, forkPoint: first, owner, orgId }, copyArtifacts)

    expect(copyArtifacts.called).to.equal(false)
  })

  it('keeps going when an artifact is gone or no longer readable, leaving its card as it was', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const seeded = seedWithArtifacts(store)
    const copyArtifacts = sinon.stub().resolves({ copies: [], failed: [{ artifactId: 'old', reason: 'not_found' }] })

    const result = await fork(seeded, copyArtifacts)

    expect(result.messageCount).to.equal(4)
    expect((store.messagesOf(result.conversation._id)[1] as any).content).to.contain('record:old')
  })

  it('fails before writing anything when an artifact could not be copied', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const seeded = seedWithArtifacts(store)
    const sessionsBefore = store.sessions.length
    const copyArtifacts = sinon.stub().resolves({ copies: [], failed: [{ artifactId: 'old', reason: 'error' }] })

    try {
      await fork(seeded, copyArtifacts)
      expect.fail('expected the fork to fail')
    } catch (error) {
      expect((error as { statusCode?: number }).statusCode).to.equal(500)
    }

    expect(store.sessions).to.have.length(sessionsBefore)
    expect(store.writes).to.deep.equal([])
  })

  it('fails before writing anything when the copy service cannot be reached', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const seeded = seedWithArtifacts(store)
    const sessionsBefore = store.sessions.length

    try {
      await fork(seeded, sinon.stub().rejects(new Error('connectors down')))
      expect.fail('expected the fork to fail')
    } catch (error) {
      expect((error as Error).message).to.equal('connectors down')
    }

    expect(store.sessions).to.have.length(sessionsBefore)
    expect(store.writes).to.deep.equal([])
  })

  it('copies the artifacts before the fork chat exists, then files the chat under the same id', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const seeded = seedWithArtifacts(store)
    const sessionsBefore = store.sessions.length
    const forkId = new Types.ObjectId().toHexString()
    let sessionsWhenCopying = -1
    const copyArtifacts = sinon.stub().callsFake(async () => {
      sessionsWhenCopying = store.sessions.length
      return { copies: [copied], failed: [] }
    })

    const artifacts = await copyArtifactsForFork(seeded.source, String(seeded.forkPoint._id), forkId, copyArtifacts as never)
    const result = await copySessionUpToMessage(
      seeded.source,
      String(seeded.forkPoint._id),
      String(seeded.owner),
      String(seeded.orgId),
      { sessionType: 'chat' },
      null,
      artifacts,
    )

    expect(sessionsWhenCopying).to.equal(sessionsBefore)
    expect(copyArtifacts.firstCall.args[0]).to.equal(forkId)
    expect(String(result.conversation._id)).to.equal(forkId)
  })

  it('answers 404, and copies nothing, when the fork point is not a message of the chat', async () => {
    const store = new InMemoryChatStore()
    store.install()
    const seeded = seedWithArtifacts(store)
    const copyArtifacts = sinon.stub()

    try {
      await copyArtifactsForFork(seeded.source, String(new Types.ObjectId()), new Types.ObjectId().toHexString(), copyArtifacts as never)
      expect.fail('expected a 404')
    } catch (error) {
      expect(error).to.be.instanceOf(NotFoundError)
    }
    expect(copyArtifacts.called).to.equal(false)
  })
})

describe('stripMessageForCopy', () => {
  it('drops the author stamp and keeps the turn as written', () => {
    const message = { content: 'c', authorUserId: 'b'.repeat(24), tools: [1], reasoning: [1], parts: [1], referenceData: [1] }
    expect(stripMessageForCopy(message)).to.deep.equal({ content: 'c', tools: [1], reasoning: [1], parts: [1], referenceData: [1] })
  })
})

const metaOf = (s: { metadata?: unknown }): Record<string, unknown> =>
  s.metadata instanceof Map ? Object.fromEntries(s.metadata) : (s.metadata as Record<string, unknown>)

describe('fork origin', () => {
  afterEach(() => {
    sinon.restore()
  })

  const seedFork = async (opts: { archive?: boolean } = {}) => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({
      orgId,
      userId: owner,
      initiator: owner,
      title: 'Quarterly numbers',
      sessionType: 'chat',
      ...(opts.archive && { isArchived: true }),
    })
    store.addMessage(source, { messageType: 'user_query', content: 'What were Q3 sales?' })
    const mid = store.addMessage(source, { messageType: 'bot_response', content: 'Q3 sales were 4M.' })
    store.addMessage(source, { messageType: 'user_query', content: 'And Q4?' })
    // The route passes a plain row whose ids are strings, which the notes keep.
    const dto = {
      _id: String(source._id),
      orgId: String(orgId),
      userId: String(owner),
      initiator: String(owner),
      title: 'Quarterly numbers',
    } as ChatSessionDto
    const { conversation } = await copySessionUpToMessage(
      dto as never,
      String(mid._id),
      String(owner),
      String(orgId),
      { sessionType: 'chat' },
    )
    return { store, orgId, owner, source: dto, mid, fork: conversation }
  }

  it('records how many messages the fork copied', async () => {
    const { fork } = await seedFork()
    expect(metaOf(fork).forkedMessageCount).to.equal(2)
  })

  it('names the original and the copy of the fork point to the owner', async () => {
    const { store, owner, source, mid, fork } = await seedFork()
    const copyOfMid = store.messagesOf(fork._id)[1]!

    // The store hands back the fork as a document, whose ids are ObjectIds; the route reads it as its plain view.
    const origin = await resolveForkOrigin(fork as never, String(owner))

    expect(origin).to.deep.equal({
      conversationId: source._id,
      messageId: String(mid._id),
      title: 'Quarterly numbers',
      atMessageId: String(copyOfMid._id),
    })
  })

  it('reads the notes whether the store gives a Map or a plain object', async () => {
    const { owner, source, mid, fork } = await seedFork()
    const asMap = { ...fork, metadata: new Map(Object.entries(metaOf(fork))) }
    const asObject = { ...fork, metadata: metaOf(fork) }
    expect((await resolveForkOrigin(asObject as never, String(owner)))?.conversationId).to.equal(source._id)
    expect((await resolveForkOrigin(asMap as never, String(owner)))?.conversationId).to.equal(source._id)
    expect((await resolveForkOrigin(asMap as never, String(owner)))?.messageId).to.equal(String(mid._id))
  })

  it('has no origin for a chat that is not a fork', async () => {
    const { owner, source } = await seedFork()
    expect(await resolveForkOrigin(source, String(owner))).to.equal(undefined)
  })

  it('has no origin when the notes do not name a message', async () => {
    const { owner, fork } = await seedFork()
    const broken = { ...fork, metadata: { forkedFromConversationId: 'x' } }
    expect(await resolveForkOrigin(broken as never, String(owner))).to.equal(undefined)
  })

  it('withholds the title from a viewer who does not own the original', async () => {
    const { source, fork } = await seedFork()
    const origin = await resolveForkOrigin(fork as never, String(oid()))
    expect(origin).to.include({ conversationId: source._id, title: null })
  })

  it('withholds the title once the original is archived', async () => {
    const { owner, fork } = await seedFork({ archive: true })
    expect((await resolveForkOrigin(fork as never, String(owner)))?.title).to.equal(null)
  })

  it('still answers, without the title, when the original no longer exists', async () => {
    const { store, owner, source, fork } = await seedFork()
    store.sessions.splice(store.sessions.findIndex((x) => String(x._id) === source._id), 1)
    expect((await resolveForkOrigin(fork as never, String(owner)))?.title).to.equal(null)
  })

  it('leaves out the position for a fork made before the count was recorded', async () => {
    const { owner, fork } = await seedFork()
    const meta = { ...metaOf(fork) }
    delete meta.forkedMessageCount
    // The plain view the conversation read passes.
    const origin = await resolveForkOrigin({ _id: String(fork._id), orgId: String(fork.orgId), agentKey: fork.agentKey, metadata: meta }, String(owner))
    expect(origin).to.not.have.property('atMessageId')
    expect(origin?.title).to.equal('Quarterly numbers')
  })

  it('does not fail the caller when the lookup breaks', async () => {
    const { owner, fork } = await seedFork()
    const repo = { findOwned: sinon.stub().rejects(new Error('db down')) }
    expect(await resolveForkOrigin(fork as never, String(owner), repo as never)).to.equal(undefined)
  })
})

describe('resolveForks', () => {
  const session = { _id: 'a'.repeat(24), orgId: 'o'.repeat(24) } as ChatSessionDto
  const fork = (id: string, title: string | undefined, meta: Record<string, unknown>) =>
    ({ _id: id, title, metadata: meta }) as unknown as ChatSessionDto

  it('names each fork and the message of this chat it was made at', async () => {
    const listForksOf = sinon.stub().resolves([
      fork('f1', 'Branch A', { forkedFromMessageId: 'm1' }),
      fork('f2', undefined, { forkedFromMessageId: 'm2' }),
    ])
    const forks = await resolveForks(session, 'u1', { listForksOf } as never)
    expect(forks).to.deep.equal([
      { conversationId: 'f1', title: 'Branch A', fromMessageId: 'm1' },
      { conversationId: 'f2', title: '', fromMessageId: 'm2' },
    ])
    expect(listForksOf.firstCall.args).to.deep.equal([
      { kind: 'chat' },
      session._id,
      { orgId: session.orgId, userId: 'u1' },
    ])
  })

  it('skips a fork whose notes do not name a message', async () => {
    const listForksOf = sinon.stub().resolves([fork('f1', 'x', {})])
    expect(await resolveForks(session, 'u1', { listForksOf } as never)).to.deep.equal([])
  })

  it('does not fail the caller when the lookup breaks', async () => {
    const listForksOf = sinon.stub().rejects(new Error('db down'))
    expect(await resolveForks(session, 'u1', { listForksOf } as never)).to.deep.equal([])
  })
})

describe('fork titles', () => {
  const source = { _id: 'c1', title: 'Refund policy' }
  const withTitles = (...titles: string[]) =>
    ({ listForksOf: sinon.stub().resolves(titles.map((title, i) => ({ _id: `f${i}`, title }))) }) as never

  it('numbers the second and later forks of one chat', () => {
    expect(buildForkTitle('Refund policy', 1)).to.equal('Fork of Refund policy')
    expect(buildForkTitle('Refund policy', 2)).to.equal('Fork of Refund policy (2)')
    expect(buildForkTitle('Refund policy', 10)).to.equal('Fork of Refund policy (10)')
  })

  it('keeps the number when a long title is cut', () => {
    const titled = buildForkTitle('x'.repeat(300), 3)
    expect(titled.length).to.equal(FORK_TITLE_MAX_LENGTH)
    expect(titled.endsWith(' (3)')).to.equal(true)
  })

  it('leaves the first fork unnumbered', async () => {
    expect(await forkTitleFor(source, 'u1', 'o1', withTitles())).to.equal('Fork of Refund policy')
  })

  it('numbers the next fork after the ones that exist', async () => {
    expect(await forkTitleFor(source, 'u1', 'o1', withTitles('Fork of Refund policy'))).to.equal('Fork of Refund policy (2)')
    expect(
      await forkTitleFor(source, 'u1', 'o1', withTitles('Fork of Refund policy', 'Fork of Refund policy (2)')),
    ).to.equal('Fork of Refund policy (3)')
  })

  it('reuses a number freed by a deleted fork instead of repeating a live one', async () => {
    expect(await forkTitleFor(source, 'u1', 'o1', withTitles('Fork of Refund policy (2)'))).to.equal('Fork of Refund policy')
    expect(
      await forkTitleFor(source, 'u1', 'o1', withTitles('Fork of Refund policy', 'Fork of Refund policy (3)')),
    ).to.equal('Fork of Refund policy (2)')
  })

  it('ignores forks the user renamed', async () => {
    expect(await forkTitleFor(source, 'u1', 'o1', withTitles('EU only'))).to.equal('Fork of Refund policy')
  })

  it("asks for the agent scope on an agent chat, and only for the caller's own forks", async () => {
    const listForksOf = sinon.stub().resolves([])
    await forkTitleFor({ ...source, agentKey: 'a1' }, 'u1', 'o1', { listForksOf } as never)
    expect(listForksOf.firstCall.args).to.deep.equal([{ kind: 'agent', agentKey: 'a1' }, 'c1', { orgId: 'o1', userId: 'u1' }])
  })

  it('still names the fork when the list cannot be read', async () => {
    const repo = { listForksOf: sinon.stub().rejects(new Error('db down')) } as never
    expect(await forkTitleFor(source, 'u1', 'o1', repo)).to.equal('Fork of Refund policy')
  })
})

describe('replaceTurnWithBranch', () => {
  const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
  const OTHER = 'bbbbbbbbbbbbbbbbbbbbbbbb'
  const target = { _id: 'cccccccccccccccccccccccc', orgId: 'dddddddddddddddddddddddd', userId: OWNER } as ChatSessionDto
  const branch = { _id: 'eeeeeeeeeeeeeeeeeeeeeeee', orgId: target.orgId, userId: OWNER } as ChatSessionDto
  const fakeRepo = (parentRows: Array<Record<string, unknown>>) => {
    const repo = {
      listMessages: sinon.stub().callsFake(async (id: string) => (id === target._id ? parentRows.map((dto) => ({ dto })) : [])),
      deleteMessages: sinon.stub().resolves(),
      appendMessages: sinon.stub().resolves([]),
    }
    return repo
  }

  it("refuses, and deletes nothing, when a row it would replace is someone else's", async () => {
    for (const theirs of [
      { _id: 'q1', messageType: 'user_query', content: 'Bob asks', authorUserId: OTHER },
      { _id: 'a1', messageType: 'bot_response', content: 'For Bob', requestedBy: OTHER },
      { _id: 'n1', messageType: 'note', content: 'Bob notes', authorUserId: OTHER },
      // A turn on the harness names its sender alone.
      ...['user_query', 'bot_response', 'error', 'tool_call'].map((messageType) => ({ _id: 's1', messageType, content: 'Bob', senderId: OTHER })),
      // A chat that was given away and back: the owner is named as author of what someone else sent.
      ...['user_query', 'note'].map((messageType) => ({ _id: 's2', messageType, content: 'Bob', senderId: OTHER, authorUserId: OWNER })),
    ]) {
      const repo = fakeRepo([{ _id: 'q0', messageType: 'user_query', content: 'Mine', authorUserId: OWNER }, theirs])
      const out = await replaceTurnWithBranch(target, branch, 2, undefined, repo as never).then(
        () => undefined,
        (e: unknown) => e,
      )
      expect(out, theirs.messageType).to.be.instanceOf(ConflictError)
      expect(repo.deleteMessages.called, theirs.messageType).to.equal(false)
      expect(await othersWroteFrom(target, 2, repo as never), theirs.messageType).to.equal(true)
    }
  })

  it('keeps a turn another participant wrote in the meantime, also when only its sender is named', async () => {
    for (const [what, theirs] of [
      ['a question', { messageType: 'user_query', senderId: OTHER }],
      ['a note', { messageType: 'note', senderId: OTHER }],
      ['an answer', { messageType: 'bot_response', senderId: OTHER }],
      // A chat that was given away and back: the owner is named as author of what someone else sent.
      ['a question with the owner as author', { messageType: 'user_query', senderId: OTHER, authorUserId: OWNER }],
      ['a note with the owner as author', { messageType: 'note', senderId: OTHER, authorUserId: OWNER }],
    ] as const) {
      const repo = fakeRepo([
        { _id: 'q0', messageType: 'user_query', content: 'Mine', senderId: OWNER },
        { _id: 't0', content: 'Theirs', ...theirs },
      ])
      const out = await replaceTurnWithBranch(target, branch, 2, undefined, repo as never).then(
        () => undefined,
        (e: unknown) => e,
      )
      expect(out, what).to.be.instanceOf(ConflictError)
      expect(repo.deleteMessages.called, what).to.equal(false)
      expect(await othersWroteFrom(target, 0, repo as never), what).to.equal(true)
    }
  })

  it("replaces rows that are all the owner's, rows from before authors were stored included", async () => {
    // Sent by the owner, with someone else named as author: the sender counts.
    expect(await othersWroteFrom(target, 0, fakeRepo([{ _id: 'q-given', messageType: 'user_query', senderId: OWNER, authorUserId: OTHER }]) as never)).to.equal(false)
    const repo = fakeRepo([
      { _id: 'q0', messageType: 'user_query', content: 'Mine', authorUserId: OWNER },
      { _id: 'a0', messageType: 'bot_response', content: 'For me', requestedBy: OWNER },
      { _id: 'q-legacy', messageType: 'user_query', content: 'Old' },
      { _id: 'a-legacy', messageType: 'bot_response', content: 'Old answer' },
      { _id: 'q-sent', messageType: 'user_query', content: 'Sent', senderId: OWNER },
      { _id: 'a-sent', messageType: 'bot_response', content: 'For the sender', senderId: OWNER },
    ])
    await replaceTurnWithBranch(target, branch, 2, undefined, repo as never)
    expect(repo.deleteMessages.calledOnce).to.equal(true)
    expect(repo.deleteMessages.firstCall.args[0]).to.deep.equal(['q0', 'a0', 'q-legacy', 'a-legacy', 'q-sent', 'a-sent'])
  })
})

describe('redactMarkedCitationRows: a copy committed after a redaction read the thread', () => {
  const repoOf = (requested: string[], redact: sinon.SinonStub, withdrawn: string[] = []) => ({
    listMessages: async () => [
      { dto: { citations: [{ citationId: 'c1' }], sourcesRead: { recordIds: ['live'] } } },
      { dto: { citations: [{ citationId: 'c2' }], sourcesRead: { recordIds: ['read-only'] } } },
      { dto: { content: 'no citations, no reads' } },
    ],
    // Neither citation is marked yet: the redaction that was requested has not committed its marks.
    getCitations: async () => [
      { _id: 'c1', metadata: { recordId: 'gone' } },
      { _id: 'c2', metadata: { recordId: 'kept' } },
    ],
    listRedactedRecordIds: async (_org: string, ids: string[]) => ids.filter((id) => requested.includes(id)),
    // The store's own rule: only those still requested when it looks.
    reopenRedactions: async (_org: string, ids: string[]) => ids.filter((id) => !withdrawn.includes(id)),
    redactRecordText: redact,
  }) as never

  it('leaves alone a record whose request was taken back after it was listed', async () => {
    const redact = sinon.stub().resolves({ citations: 0, messages: 1 })
    await redactMarkedCitationRows('s1', 'o1', repoOf(['gone', 'read-only'], redact, ['read-only']))
    expect(redact.calledOnce).to.equal(true)
    expect(redact.firstCall.args[1]).to.deep.equal(['gone'])
    // It records no request of its own either.
    expect(redact.firstCall.args[2]).to.include({ stillRequested: true })
    await redactMarkedCitationRows('s1', 'o1', repoOf(['read-only'], redact, ['read-only']))
    expect(redact.calledOnce).to.equal(true)
  })

  it('redacts again every record its rows name that a redaction was requested for, by a linked citation (marked or not) or a read', async () => {
    const redact = sinon.stub().resolves({ citations: 0, messages: 2 })
    await redactMarkedCitationRows('s1', 'o1', repoOf(['gone', 'read-only'], redact))
    expect(redact.calledOnce).to.equal(true)
    expect(redact.firstCall.args[0]).to.equal('o1')
    expect([...(redact.firstCall.args[1] as string[])].sort()).to.deep.equal(['gone', 'read-only'])
  })

  it('redacts nothing when no record its rows name was requested', async () => {
    const redact = sinon.stub().resolves({ citations: 0, messages: 0 })
    await redactMarkedCitationRows('s1', 'o1', repoOf([], redact))
    expect(redact.called).to.equal(false)
  })
})

describe("a fork of the forker's own answers built with an agent", () => {
  afterEach(() => {
    resetVisibility()
    sinon.restore()
  })

  // As a deployment that checks agent use against the request does: a read with no request behind it cannot say.
  const agentUseByRequest = (usable: boolean) =>
    configureVisibility({
      labelRule: async () => true,
      canUseAgent: async (reader) => (reader.identity === undefined ? undefined : usable),
    })

  const agentChat = () => {
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Agent chat', sessionType: 'agent', agentKey: 'helper' })
    const content = 'The helper says the launch is on track.'
    const parts = [{ type: 'text', content }]
    const ver = String(oid())
    const direct = { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [{ key: 'helper', kind: 'config' }], chat: [], projects: [], marks: [] }
    store.addMessage(source, { messageType: 'user_query', content: 'Is the launch on track?', authorUserId: owner })
    const answer = store.addMessage(source, {
      messageType: 'bot_response',
      requestedBy: owner,
      content,
      parts,
      labelVer: ver,
      provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct, parents: [], complete: true, tagset: 1, pub: false },
    } as never)
    const identity = { userId: String(owner), orgId: String(orgId), authHeaders: {}, requestKey: {} }
    return { store, orgId, owner, source, answer, identity }
  }

  it("copies the answer when the forker's request is passed and they may use the agent", async () => {
    agentUseByRequest(true)
    const { store, orgId, owner, source, answer, identity } = agentChat()

    const result = await copySessionUpToMessage(
      source, String(answer._id), String(owner), String(orgId), { sessionType: 'agent', agentKey: 'helper' },
      undefined, undefined, {}, identity,
    )

    expect(result.messageCount).to.equal(2)
    expect(store.messagesOf(result.conversation._id).map((m) => m.messageType)).to.deep.equal(['user_query', 'bot_response'])
  })

  it('still leaves the answer behind when the forker may no longer use the agent', async () => {
    agentUseByRequest(false)
    const { store, orgId, owner, source, answer, identity } = agentChat()

    const result = await copySessionUpToMessage(
      source, String(answer._id), String(owner), String(orgId), { sessionType: 'agent', agentKey: 'helper' },
      undefined, undefined, {}, identity,
    )

    expect(store.messagesOf(result.conversation._id).map((m) => m.messageType)).to.deep.equal(['user_query'])
  })
})

describe('who a copied row is by', () => {
  afterEach(() => {
    resetVisibility()
    registerUpstreams({})
    sinon.restore()
  })

  describe("a fork of another person's answer that replied before its last reply", () => {
    afterEach(() => resetVisibility())

    /** Dana's answer with two replies, forked by Bob, who opens rec-1: the answer as the fork stores it. */
    const forked = async (sourcesRead: object | undefined, by: 'bob' | 'dana' = 'bob') => {
      sinon.restore()
      configureVisibility({
        labelRule: async () => true,
        readable: async (_who, ids) => ({ readable: new Set(ids.filter((id) => id === 'rec-1')), asked: new Set(ids), deleted: new Set<string>(), failed: false, validUntil: Date.now() + 30_000 }),
      })
      const store = new InMemoryChatStore()
      store.install()
      const orgId = oid()
      const people = { dana: oid(), bob: oid() }
      const source = store.addSession({ orgId, userId: people.dana, initiator: people.dana, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: people.bob, accessLevel: 'write' }] })
      store.addMessage(source, { messageType: 'user_query', content: 'A story, please', authorUserId: people.dana })
      const parts = [
        { type: 'text', content: 'THE STORY' },
        { type: 'user_input', content: 'Quoted excerpt:\n"""\nQUOTED WORDS\n"""\n\nNow say quince', messageSeq: 1 },
        { type: 'text', content: 'quince', isFinal: true },
      ]
      const ver = String(oid())
      const direct = { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] }
      const at = store.addMessage(source, {
        messageType: 'bot_response',
        requestedBy: people.dana,
        content: 'quince',
        parts,
        labelVer: ver,
        provenance: { v: 5, ver, contentHash: labelContentHash('quince', parts), direct, parents: [], complete: true, tagset: 1, pub: false },
        ...(sourcesRead !== undefined && { sourcesRead }),
      } as never)
      const result = await copySessionUpToMessage(source, String(at._id), String(people[by]), String(orgId), { sessionType: 'chat' })
      const answer = store.messagesOf(result.conversation._id)[1] as unknown as { content: string; parts: Array<Record<string, unknown>> }
      return { answer, dana: String(people.dana) }
    }

    it('keeps them, and names who added the message, when everything the run read is open to the forker', async () => {
      const { answer, dana } = await forked({ recordIds: ['rec-1'], complete: true, callsCounted: true })
      expect(answer.content).to.equal('quince')
      expect(answer.parts.map((part) => part.content)).to.deep.equal(['THE STORY', 'Now say quince', 'quince'])
      expect(String(answer.parts[1]?.askedBy)).to.equal(dana)
    })

    it('keeps the last reply alone when a source is closed to the forker, or the list does not count every call', async () => {
      for (const list of [{ recordIds: ['rec-1', 'rec-2'], complete: true, callsCounted: true }, { recordIds: ['rec-1'], complete: true }, undefined]) {
        const { answer } = await forked(list)
        expect(answer.content).to.equal('quince')
        expect(JSON.stringify(answer), JSON.stringify(list)).to.not.match(/STORY|QUOTED/)
      }
    })

    it("the asker's own fork keeps the answer as she had it", async () => {
      const { answer } = await forked(undefined, 'dana')
      expect(answer.parts.map((part) => String(part.content).replace(/[^]*"""\n\n/, ''))).to.deep.equal(['THE STORY', 'Now say quince', 'quince'])
      expect(answer.parts[1]).to.not.have.property('askedBy')
    })
  })

  it("the forker's own questions and card answers name them; another person's rows name nobody", async () => {
    const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never
    registerAppUpstreams(appConfig)
    // The agent both answers name can open what it read.
    const backend = new FakeAIBackend()
    backend.install()
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => ({
      status: 200,
      body: { agentKey: body.agentKey, accessible: body.agentKey === 'agent-1' ? ['rec-1'] : [], deleted: [], published: [], publishedUnread: [], accessibleUrls: [], unmatchedUrls: [], names: {} },
    }))
    configureVisibility({ appConfig: () => appConfig, labelRule: async () => true, canUseAgent: async () => true, isServiceAgent: async () => true })
    const store = new InMemoryChatStore()
    store.install()
    const orgId = oid()
    const owner = oid()
    const bob = oid()
    const source = store.addSession({ orgId, userId: owner, initiator: owner, title: 'Room', sessionType: 'chat', isShared: true, sharedWith: [{ userId: bob, accessLevel: 'write' }] })
    const labelled = (content: string) => {
      const ver = String(oid())
      const parts = [{ type: 'text', content }]
      const direct = { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [{ key: 'agent-1', kind: 'service' }], chat: [], projects: [], marks: [] }
      return { content, parts, labelVer: ver, provenance: { v: 5, ver, contentHash: labelContentHash(content, parts), direct, parents: [], complete: true, tagset: 1, pub: false } }
    }
    store.addMessage(source, { messageType: 'user_query', content: 'Which deck leads?', authorUserId: owner })
    store.addMessage(source, { messageType: 'tool_call', content: '', requestedBy: owner })
    // A row with no author stored is the owner's, the forker here.
    store.addMessage(source, { messageType: 'user_query', content: 'User selections:\n1. "Which deck?" → Board', answersCard: 'card' })
    // A service agent's run read these as the agent; each person's own answer is judged without them, a copy of another's is not.
    const sourcesRead = { recordIds: ['rec-1'], complete: true, asAgent: true }
    store.addMessage(source, { messageType: 'bot_response', requestedBy: owner, sourcesRead, ...labelled('The board deck leads.') } as never)
    store.addMessage(source, { messageType: 'user_query', content: 'And the budget?', authorUserId: bob })
    const last = store.addMessage(source, { messageType: 'bot_response', requestedBy: bob, sourcesRead, ...labelled('The budget is flat.') } as never)

    const result = await copySessionUpToMessage(source, String(last._id), String(owner), String(orgId), { sessionType: 'chat' })

    const copied = store.messagesOf(result.conversation._id) as unknown as Array<Record<string, unknown>>
    const byContent = new Map(copied.map((m) => [m.content, m]))
    expect(copied.map((m) => m.content)).to.include.members(['And the budget?', 'The budget is flat.'])
    expect(String(byContent.get('Which deck leads?')?.authorUserId)).to.equal(String(owner))
    expect(String(byContent.get('User selections:\n1. "Which deck?" → Board')?.authorUserId)).to.equal(String(owner))
    // An answer is by whoever asked for it, as before.
    expect(byContent.get('The board deck leads.')).to.not.have.property('authorUserId')
    expect(String(byContent.get('The board deck leads.')?.requestedBy)).to.equal(String(owner))
    expect(byContent.get('And the budget?')).to.not.have.property('authorUserId')
    expect(byContent.get('The board deck leads.')?.sourcesRead).to.deep.equal({ ...sourcesRead, memories: false })
    expect(byContent.get('The budget is flat.')?.sourcesRead).to.deep.equal({ recordIds: ['rec-1'], complete: true, memories: false })
  })
})
