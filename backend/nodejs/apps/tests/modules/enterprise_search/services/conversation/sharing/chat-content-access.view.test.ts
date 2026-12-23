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
})
