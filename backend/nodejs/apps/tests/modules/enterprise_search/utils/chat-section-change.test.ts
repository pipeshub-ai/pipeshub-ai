import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  announceSectionChange,
  announceToReaders,
  CHAT_SECTION_CHANGED_EVENT,
  useChatReaders,
} from '../../../../src/modules/enterprise_search/utils/chat-section-change'
import { NotificationContainer } from '../../../../src/modules/notification/container/notification.container'

/**
 * `announceSectionChange`: one `chatSectionChanged` per reader, to their own room, with the chat's and the project's
 * ids only; nothing for a chat in no project or with no reader; and never a throw, since the change is already saved.
 */
describe('announceSectionChange', () => {
  let emitted: Array<{ room: string; event: string; data: unknown }>
  let fail = false

  beforeEach(() => {
    emitted = []
    fail = false
    sinon.stub(NotificationContainer, 'getNotificationService').returns({
      emitToRoom: (room: string, event: string, data: unknown) => {
        if (fail) throw new Error('adapter down')
        emitted.push({ room, event, data })
        return true
      },
    } as never)
  })
  afterEach(() => sinon.restore())

  it('tells each reader once, in their own room, with ids only', () => {
    const owner = { toString: () => 'u-owner' }
    announceSectionChange({
      conversationId: 'c-1',
      projectId: { toString: () => 'p-1' },
      readers: [owner, 'u-ann', 'u-owner', '', null, undefined, 'u-ann', {}, 7],
    })
    expect(emitted).to.deep.equal([
      { room: 'u-owner', event: CHAT_SECTION_CHANGED_EVENT, data: { conversationId: 'c-1', projectId: 'p-1' } },
      { room: 'u-ann', event: CHAT_SECTION_CHANGED_EVENT, data: { conversationId: 'c-1', projectId: 'p-1' } },
    ])
    expect(CHAT_SECTION_CHANGED_EVENT).to.equal('chatSectionChanged')
  })

  it('tells nobody about a chat in no project, or with nobody to tell', () => {
    announceSectionChange({ conversationId: 'c-1', projectId: undefined, readers: ['u-owner'] })
    announceSectionChange({ conversationId: 'c-1', projectId: null, readers: ['u-owner'] })
    announceSectionChange({ conversationId: 'c-1', projectId: '', readers: ['u-owner'] })
    announceSectionChange({ conversationId: 'c-1', projectId: {}, readers: ['u-owner'] })
    announceSectionChange({ conversationId: 'c-1', projectId: 'p-1', readers: [] })
    announceSectionChange({ conversationId: '', projectId: 'p-1', readers: ['u-owner'] })
    expect(emitted).to.deep.equal([])
  })

  it('never throws: with no socket server, or when a push fails', () => {
    fail = true
    expect(() => announceSectionChange({ conversationId: 'c-1', projectId: 'p-1', readers: ['a', 'b'] })).to.not.throw()
    sinon.restore()
    sinon.stub(NotificationContainer, 'getNotificationService').returns(null)
    expect(() => announceSectionChange({ conversationId: 'c-1', projectId: 'p-1', readers: ['a'] })).to.not.throw()
  })

  describe('announceToReaders', () => {
    const chat = { orgId: 'o-1', conversationId: 'c-1' }
    let asked: Array<readonly string[]>
    beforeEach(() => {
      asked = []
      // The read check: it lets Ann read the chat, and nobody else, its owner included.
      useChatReaders(async (_chat, userIds) => {
        asked.push(userIds)
        return userIds.filter((id) => id === 'u-ann')
      })
    })
    afterEach(() => useChatReaders(undefined))

    it('tells only the people the read check admits, the owner too, after one check for all of them', async () => {
      await announceToReaders(chat, 'p-1', ['u-owner', 'u-ann', 'u-ann'])
      expect(asked).to.deep.equal([['u-owner', 'u-ann']])
      expect(emitted).to.deep.equal([
        { room: 'u-ann', event: CHAT_SECTION_CHANGED_EVENT, data: { conversationId: 'c-1', projectId: 'p-1' } },
      ])
    })

    it('a chat in no project asks nothing and tells nobody; a failed check tells nobody', async () => {
      await announceToReaders(chat, undefined, ['u-owner', 'u-ann'])
      expect(asked).to.deep.equal([])
      useChatReaders(async () => {
        throw new Error('store down')
      })
      await announceToReaders(chat, 'p-1', ['u-owner', 'u-ann'])
      expect(emitted).to.deep.equal([])
    })
  })
})
