import { expect } from 'chai'
import { sharedChatLink } from '../../../../src/modules/enterprise_search/utils/share-notification'

/** Where a share notice opens the chat: inside its agent, or inside its project, in the chat's own workspace. */
describe('sharedChatLink', () => {
  it('opens a chat in no project with only the chat and its workspace', () => {
    expect(sharedChatLink('c1', undefined, 'o1')).to.equal('/chat/?conversationId=c1&orgId=o1')
  })

  it('opens a project chat inside its project', () => {
    expect(sharedChatLink('c1', undefined, 'o1', 'p1')).to.equal('/chat/?projectId=p1&conversationId=c1&orgId=o1')
  })

  it('opens an agent chat inside its agent and never names a project', () => {
    expect(sharedChatLink('c1', 'agent-1', 'o1', 'p1')).to.equal('/chat/?agentId=agent-1&conversationId=c1&orgId=o1')
  })

  it('ignores an empty project', () => {
    expect(sharedChatLink('c1', undefined, undefined, '')).to.equal('/chat/?conversationId=c1')
  })
})
