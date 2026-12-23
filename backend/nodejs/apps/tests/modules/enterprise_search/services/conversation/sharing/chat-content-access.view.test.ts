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

const timedOut = (): Error => Object.assign(new Error('The operation was aborted due to timeout'), { name: 'TimeoutError' })

describe('a viewer’s file permission syncs', () => {
  beforeEach(() => viewSyncBreaker.reset())
  afterEach(() => {
    sinon.restore()
    viewSyncBreaker.reset()
  })

  it('run side by side: the read waits for the slower one, not for both in turn', async () => {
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
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 403, data: {}, msg: '' } as never)
    const access = new RecordPermissionChatContentAccess()
    for (let i = 0; i < 4; i += 1) await access.viewed(view())
    expect(execute.callCount).to.equal(8)
  })

  it("the owner's own view sends nothing", async () => {
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: {}, msg: '' } as never)
    await new RecordPermissionChatContentAccess().viewed(view({ viewerId: 'aaaaaaaaaaaaaaaaaaaaaaaa' }))
    expect(execute.callCount).to.equal(0)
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

    // Not known who attached it: only what the owner attaches on the page itself.
    asked.length = 0
    read.rejects(new Error('store down'))
    await opened([...page, attaching('here')], 2)
    expect(asked).to.deep.equal([['here']])
  })
})
