import { expect } from 'chai'
import sinon from 'sinon'
import { AIServiceCommand } from '../../../../../../src/libs/commands/ai_service/ai.service.command'
import { getConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import {
  RecordPermissionChatContentAccess,
  viewSyncBreaker,
  type ConversationView,
} from '../../../../../../src/modules/enterprise_search/services/conversation/sharing/chat-content-access'

/**
 * What a viewer's page read waits for in the file permission syncs: both syncs at once, and none while the query
 * service keeps failing them, so an outage holds a read for one sync's budget at most and then not at all.
 */

const appConfig = { aiBackend: 'http://query:8000', jwtSecret: 'j', scopedJwtSecret: 's' } as never

const view = (over: Partial<ConversationView> = {}): ConversationView => ({
  appConfig,
  conversationId: 'dddddddddddddddddddddddd',
  ownerId: 'aaaaaaaaaaaaaaaaaaaaaaaa',
  viewerId: 'cccccccccccccccccccccccc',
  orgId: 'bbbbbbbbbbbbbbbbbbbbbbbb',
  page: 1,
  // An attachment on the page, so both syncs run.
  messages: [{ messageType: 'user_query', attachments: [{ recordId: 'att-1' }] }],
  ...over,
})

/** A command as it is sent: the body is JSON text and the header names are lower case. */
type Sent = { uri: string; headers: Record<string, string>; body: string }
const bodyOf = (command: Sent) => JSON.parse(command.body) as { userIds?: string[]; recordIds?: string[] }

/** The chat's stored messages are those of the page. */
const pageStored = () =>
  sinon.stub(getConversationRepository(), 'listAttachmentsAndCitedRecords').resolves(view().messages as never)

const timedOut = (): Error => Object.assign(new Error('The operation was aborted due to timeout'), { name: 'TimeoutError' })

describe('a viewer’s file permission syncs', () => {
  beforeEach(() => viewSyncBreaker.reset())
  afterEach(() => {
    sinon.restore()
    viewSyncBreaker.reset()
  })

  it('run side by side: the read waits for the slower one, not for both in turn', async () => {
    pageStored()
    const started: string[] = []
    const release: Array<() => void> = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: { uri: string }) {
      started.push(this.uri)
      return new Promise((resolve) => release.push(() => resolve({ statusCode: 200, data: {}, msg: '' } as never)))
    })

    const viewed = new RecordPermissionChatContentAccess().viewed(view())
    await new Promise((resolve) => setImmediate(resolve))
    expect(started, 'both went out before either answered').to.deep.equal([
      'http://query:8000/api/v1/chat/artifacts/permissions',
      'http://query:8000/api/v1/chat/attachments/permissions',
    ])
    for (const done of release) done()
    await viewed
  })

  it('are not sent while they keep failing, and a view then waits for none', async () => {
    pageStored()
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').rejects(timedOut())
    const access = new RecordPermissionChatContentAccess()

    // Five timeouts in a row open the breaker: three views of two syncs each, the third view's two sent together.
    for (let i = 0; i < 3; i += 1) await access.viewed(view())
    const sent = execute.callCount
    expect(sent).to.equal(6)
    await access.viewed(view())
    expect(execute.callCount, 'nothing more is sent').to.equal(sent)
  })

  it('an answer from the service, even a refusal, keeps them going', async () => {
    pageStored()
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 403, data: {}, msg: '' } as never)
    const access = new RecordPermissionChatContentAccess()
    for (let i = 0; i < 4; i += 1) await access.viewed(view())
    expect(execute.callCount).to.equal(8)
  })

  it('a store that does not say whose the files are holds a view for a part of its budget only', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    const never = new Promise<never>(() => undefined)
    const rows = sinon.stub(getConversationRepository(), 'listAttachmentsAndCitedRecords').returns(never)
    const holding = sinon.stub(getConversationRepository(), 'listOwnedChatsHolding').returns(never)
    const sent: Array<[string, number | undefined]> = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: { uri: string; timeoutMs?: number }) {
      sent.push([this.uri.split('/').at(-2)!, this.timeoutMs])
      return { statusCode: 200, data: {}, msg: '' } as never
    })
    const access = new RecordPermissionChatContentAccess()

    // A chat taken over looks twice; the second look finds the second used up, and its timer still takes 1 ms.
    const taken = { earlierOwnerIds: ['eeeeeeeeeeeeeeeeeeeeeeee'], viewerId: 'aaaaaaaaaaaaaaaaaaaaaaaa' }
    for (const [over, left] of [[{}, 2000], [taken, 1999]] as const) {
      sent.length = 0
      let done = false
      const viewed = access.viewed(view(over)).then(() => { done = true })
      await clock.tickAsync(999)
      expect(sent).to.deep.equal([])
      await clock.tickAsync(3)
      expect(done, 'the view goes on').to.equal(true)
      // Not known whose they are: no attachment is asked for, and the made files get what is left of the budget.
      expect(sent).to.deep.equal([['artifacts', left]])
      await viewed
    }
    expect([rows.callCount, holding.callCount]).to.deep.equal([2, 1])
  })

  it("the owner's own view sends nothing", async () => {
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {}, msg: '' } as never)
    await new RecordPermissionChatContentAccess().viewed(view({ viewerId: 'aaaaaaaaaaaaaaaaaaaaaaaa' }))
    expect(execute.callCount).to.equal(0)
  })

  it('a chat taken over asks for each owner it had, and a new owner is given what the earlier ones left', async () => {
    const [ann, bob, carol] = ['aaaaaaaaaaaaaaaaaaaaaaaa', 'eeeeeeeeeeeeeeeeeeeeeeee', 'cccccccccccccccccccccccc']
    const sent: Array<[string, string, unknown]> = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: Sent) {
      const token = this.headers.authorization!.split('.')[1]!
      const { userId } = JSON.parse(Buffer.from(token, 'base64url').toString()) as { userId: string }
      sent.push([userId, this.uri.split('/').at(-2)!, bodyOf(this).userIds])
      return { statusCode: 200, data: {}, msg: '' } as never
    })
    sinon.stub(getConversationRepository(), 'listAttachmentsAndCitedRecords').resolves(view().messages as never)
    sinon.stub(getConversationRepository(), 'listOwnedChatsHolding').resolves([{ sessionId: view().conversationId, recordIds: ['att-1'], attached: ['att-1'] }])
    const access = new RecordPermissionChatContentAccess()

    await access.viewed(view({ earlierOwnerIds: [bob], viewerId: ann }))
    // The attachments before the files made from them.
    expect(sent).to.deep.equal([[bob, 'attachments', [ann]], [bob, 'artifacts', [ann]]])

    sent.length = 0
    await access.viewed(view({ earlierOwnerIds: [bob], viewerId: carol }))
    expect(sent.map(([owner, records]) => `${owner[0]} ${records}`).sort()).to.deep.equal(['a artifacts', 'a attachments', 'e artifacts', 'e attachments'])

    sent.length = 0
    await access.viewed(view({ earlierOwnerIds: [bob], viewerId: bob }))
    expect(new Set(sent.map(([owner]) => owner)), 'never for their own files').to.deep.equal(new Set([ann]))
  })

  it('the first page of a chat taken over asks for the attachments of every page, before the files made from them', async () => {
    const [ann, bob] = ['aaaaaaaaaaaaaaaaaaaaaaaa', 'eeeeeeeeeeeeeeeeeeeeeeee']
    const sent: Array<[string, string[] | undefined]> = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: Sent) {
      sent.push([this.uri.split('/').at(-2)!, bodyOf(this).recordIds])
      return { statusCode: 200, data: {}, msg: '' } as never
    })
    const stored = sinon.stub(getConversationRepository(), 'listAttachmentsAndCitedRecords')
    stored.resolves(['att-1', 'att-old'].map((recordId) => ({ messageType: 'user_query', attachments: [{ recordId }] })) as never)
    const holding = sinon.stub(getConversationRepository(), 'listOwnedChatsHolding')
    holding.callsFake(async (_org, files) => [{ sessionId: view().conversationId, recordIds: files.map((f) => f.recordId), attached: [] }])
    const access = new RecordPermissionChatContentAccess()
    const taken = { earlierOwnerIds: [bob], viewerId: ann }

    await access.viewed(view(taken))
    expect(sent).to.deep.equal([['attachments', ['att-1', 'att-old']], ['artifacts', undefined]])

    // A later page, and a first page whose chat could not be read, ask for the page's own.
    sent.length = 0
    await access.viewed(view({ ...taken, page: 2 }))
    expect(sent).to.deep.equal([['attachments', ['att-1']]])
    expect(stored.callCount).to.equal(1)
    sent.length = 0
    stored.rejects(new Error('store down'))
    await access.viewed(view(taken))
    expect(sent).to.deep.equal([['attachments', ['att-1']], ['artifacts', undefined]])
  })

  it("no owner's artifacts are asked for before every owner's attachments are given", async () => {
    const [bob, carol] = ['eeeeeeeeeeeeeeeeeeeeeeee', 'cccccccccccccccccccccccc']
    const started: string[] = []
    const release: Array<() => void> = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: { uri: string }) {
      started.push(this.uri.split('/').at(-2)!)
      return new Promise((resolve) => release.push(() => resolve({ statusCode: 200, data: {}, msg: '' } as never)))
    })
    pageStored()
    sinon.stub(getConversationRepository(), 'listOwnedChatsHolding').resolves([{ sessionId: view().conversationId, recordIds: ['att-1'], attached: ['att-1'] }])
    const settled = () => new Promise((resolve) => setImmediate(resolve))

    const viewed = new RecordPermissionChatContentAccess().viewed(view({ earlierOwnerIds: [bob], viewerId: carol }))
    await settled()
    expect(started, 'one for each owner, side by side').to.deep.equal(['attachments', 'attachments'])
    release[0]!()
    await settled()
    expect(started, 'the other owner’s are still out').to.have.length(2)
    release[1]!()
    await settled()
    expect(started.slice(2)).to.deep.equal(['artifacts', 'artifacts'])
    for (const done of release) done()
    await viewed
  })

  it('the artifacts of a chat taken over get what the attachments left of the budget, and are always asked for', async () => {
    const [bob, carol] = ['eeeeeeeeeeeeeeeeeeeeeeee', 'cccccccccccccccccccccccc']
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    pageStored()
    sinon.stub(getConversationRepository(), 'listOwnedChatsHolding').resolves([{ sessionId: view().conversationId, recordIds: ['att-1'], attached: ['att-1'] }])
    const sent: Array<[string, number]> = []
    let attachmentsTake = 0
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: { uri: string; timeoutMs?: number }) {
      const records = this.uri.split('/').at(-2)!
      sent.push([records, this.timeoutMs!])
      if (records === 'attachments') await new Promise((resolve) => setTimeout(resolve, attachmentsTake))
      return { statusCode: 200, data: {}, msg: '' } as never
    })

    for (const [take, left] of [[0, 3000], [1200, 1800], [2500, 500]] as const) {
      sent.length = 0
      attachmentsTake = take
      const viewed = new RecordPermissionChatContentAccess().viewed(view({ earlierOwnerIds: [bob], viewerId: carol }))
      await clock.tickAsync(take)
      await viewed
      expect(sent).to.deep.equal([['attachments', 2500], ['attachments', 2500], ['artifacts', left], ['artifacts', left]])
      expect(take + left, 'one budget for the whole view').to.equal(3000)
    }
  })

  it('each owner of a chat taken over is asked for the files the chat holds for them, not for others it names', async () => {
    const [ann, bob, carol] = ['aaaaaaaaaaaaaaaaaaaaaaaa', 'eeeeeeeeeeeeeeeeeeeeeeee', 'cccccccccccccccccccccccc']
    const sent: Array<[string, string[]]> = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: Sent) {
      const { userId } = JSON.parse(Buffer.from(this.headers.authorization!.split('.')[1]!, 'base64url').toString()) as { userId: string }
      const { recordIds } = bodyOf(this)
      if (recordIds) sent.push([userId, recordIds])
      return { statusCode: 200, data: {}, msg: '' } as never
    })
    const rows = ['anns', 'bobs', 'named'].map((recordId) => ({ messageType: 'user_query', attachments: [{ recordId }] }))
    sinon.stub(getConversationRepository(), 'listAttachmentsAndCitedRecords').resolves(rows as never)
    const holding = sinon.stub(getConversationRepository(), 'listOwnedChatsHolding')
    // A file held for them in another chat counts for nothing in this one.
    holding.callsFake(async (_org, files) => [
      { sessionId: 'ffffffffffffffffffffffff', recordIds: ['named'], attached: ['named'] },
      { sessionId: view().conversationId, recordIds: [files[0]!.ownerId === bob ? 'bobs' : 'anns'], attached: [] },
    ])
    const access = new RecordPermissionChatContentAccess()
    const taken = { earlierOwnerIds: [bob], messages: rows }

    await access.viewed(view({ ...taken, viewerId: ann }))
    expect(sent).to.deep.equal([[bob, ['bobs']]])
    sent.length = 0
    await access.viewed(view({ ...taken, viewerId: carol }))
    expect(sent).to.have.deep.members([[ann, ['anns']], [bob, ['bobs']]])

    // Not known whose they are: none is asked for.
    sent.length = 0
    holding.rejects(new Error('store down'))
    await access.viewed(view({ ...taken, viewerId: carol }))
    expect(sent).to.deep.equal([])
  })
})

describe('the chat attachments asked for in the owner’s name', () => {
  const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
  const WRITER = 'eeeeeeeeeeeeeeeeeeeeeeee'
  const READER = 'cccccccccccccccccccccccc'
  const attaching = (recordId: string, who: object = {}) => ({ messageType: 'user_query', attachments: [{ recordId }], ...who })
  const citing = (recordId: string, who: object = {}) => ({
    messageType: 'bot_response',
    citations: [{ citationId: { metadata: { recordId, connector: 'ATTACHMENTS' } } }],
    ...who,
  })
  let asked: Array<string[] | undefined>

  beforeEach(() => {
    viewSyncBreaker.reset()
    asked = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: { uri: string; body: string }) {
      if (this.uri.endsWith('/attachments/permissions')) asked.push((JSON.parse(this.body) as { recordIds: string[] }).recordIds)
      return { statusCode: 200, data: {}, msg: '' } as never
    })
  })
  afterEach(() => {
    sinon.restore()
    viewSyncBreaker.reset()
  })

  const stored = (rows: object[]) =>
    sinon.stub(getConversationRepository(), 'listAttachmentsAndCitedRecords').resolves(rows as never)
  const opened = (messages: object[], page = 1) => new RecordPermissionChatContentAccess().viewed(view({ messages, page }))
  const shared = () =>
    new RecordPermissionChatContentAccess().shared({ appConfig, conversationId: view().conversationId, ownerId: OWNER, orgId: view().orgId, userIds: [READER] })

  for (const [how, who] of [
    ['its sender', { senderId: WRITER }],
    ['its author', { authorUserId: WRITER }],
    ['who asked for it', { requestedBy: WRITER }],
  ] as const) {
    it(`a file on a message that names another person as ${how} is not asked for, opened or shared`, async () => {
      const rows = [attaching('owners'), attaching('named', who)]
      stored(rows)
      await opened(rows)
      await shared()
      expect(asked).to.deep.equal([['owners'], ['owners']])
    })
  }

  it('each file counts for the person who added it to the question, whoever wrote the question', async () => {
    const by = (recordId: string, userId: string) => ({ filesPutBy: [{ recordId, userId }] })
    const mine = { messageType: 'user_query', attachments: [{ recordId: 'first' }, { recordId: 'second' }] }
    const others = attaching('third', { senderId: WRITER })
    // The page a viewer is given does not say who added a file; the stored messages do.
    stored([{ ...mine, ...by('second', WRITER) }, { ...others, ...by('third', OWNER) }])
    await opened([mine, others])
    await shared()
    expect(asked).to.deep.equal([['first', 'third'], ['first', 'third']])
  })

  it('nothing is asked for in a chat whose files other people attached', async () => {
    const rows = [attaching('named', { senderId: WRITER }), citing('named')]
    stored(rows)
    await opened(rows)
    await shared()
    expect(asked).to.deep.equal([])
  })

  it('a file the owner attached is asked for, whoever else attaches or cites it', async () => {
    const rows = [attaching('owners', { authorUserId: OWNER }), attaching('owners', { senderId: WRITER }), citing('owners', { requestedBy: WRITER })]
    stored(rows)
    await opened(rows)
    await shared()
    expect(asked).to.deep.equal([['owners'], ['owners']])
  })

  it('a copied message that names nobody counts as the owner’s, and so does a file only its answers cite', async () => {
    const rows = [attaching('kept', { copied: true }), citing('cited', { copied: true })]
    stored(rows)
    await opened(rows)
    await shared()
    expect(asked).to.deep.equal([['kept', 'cited'], ['kept', 'cited']])
  })

  it('a file cited on the page is judged by the messages of every page', async () => {
    const page = [citing('owners'), citing('named')]
    const read = stored([attaching('older'), attaching('owners'), attaching('named', { senderId: WRITER }), ...page])
    await opened(page, 2)
    expect(asked).to.deep.equal([['owners']])

    // Not known who added them, not even the page's own: a question can hold a file somebody else added to it.
    asked.length = 0
    read.rejects(new Error('store down'))
    await opened([...page, attaching('here')], 2)
    expect(asked).to.deep.equal([])
  })
})
