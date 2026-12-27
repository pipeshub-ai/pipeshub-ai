/** The Slack bot's turns in a chat its person also uses in the web app, through the routes. */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { CONVERSATION_ROUTES, urlOf } from '../helpers/conversation-routes'
import { ACTORS, ORG, buildRouters } from '../helpers/conversation-world'
import { invokeRoute } from '../helpers/route-invoker'
import { turnWorld, worldAppConfig } from '../helpers/turn-world'
import { settle, streamCalled } from './chat-test-harness'

const thread = (channel: string) => ({ slackThread: { channel, threadTs: '1792183630.868055' } })
const IN_CHANNEL = thread('C0123456789')
const IN_DIRECT_MESSAGE = thread('D0123456789')

describe('what the Slack bot’s next turn is given of the chat', () => {
  beforeEach(() => registerAppUpstreams(worldAppConfig))
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  /** Two turns of the bot around one the person sent in the web app; what the last one was given. */
  const around = async (end: 'answered' | 'failed', last: Record<string, unknown>, first = last): Promise<unknown[]> => {
    const w = turnWorld({ isShared: false, sharedWith: [], projectId: undefined, projectVisibility: 'private' })
    const { chat } = buildRouters({ stop: false, deps: w.deps } as never) as unknown as { chat: never }
    const { userId } = ACTORS.A
    const web = { user: { userId: String(userId), orgId: String(ORG), email: 'A@example.com' } }
    const bot = { ...web, request: { tokenPayload: { email: 'A@example.com', orgId: String(ORG) } } }
    let sent = 0
    const send = async (url: string, body: object, as: object, finish: () => Promise<void> | void): Promise<void> => {
      const done = invokeRoute(chat, { method: 'post', url, body, ...as } as never)
      await streamCalled(w.s.ai, (sent += 1))
      await finish()
      await settle()
      expect((await done).error).to.equal(undefined)
    }
    const at = (id: string) => urlOf(CONVERSATION_ROUTES.find((r) => r.id === id)!, { conversationId: String(w.created()[0]!._id) })
    await send('/internal/stream', { query: 'From Slack', chatMode: 'quick', ...first }, bot, () => w.answerStream('One.'))
    await send(at('C3'), { query: 'From the web app', chatMode: 'internal_search' }, web, () => {
      if (end === 'answered') return w.answerStream('Two.')
      w.s.ai.send('RUN_ERROR', { runId: 'run-root', message: 'boom' })
      return w.s.ai.finish()
    })
    await send(at('C4'), { query: 'From Slack again', chatMode: 'quick', ...last }, bot, () => w.answerStream('Three.'))
    return (w.s.ai.streamCalls.at(-1)!.body as { previousConversations: unknown[] }).previousConversations
  }

  for (const end of ['answered', 'failed'] as const) {
    it(`in a channel: nothing of the chat, whose turn in the web app ${end}`, async () => {
      expect(await around(end, IN_CHANNEL)).to.deep.equal([])
    })

    it(`in a direct message: the chat’s turns, as before, whose turn in the web app ${end}`, async () => {
      expect(JSON.stringify(await around(end, IN_DIRECT_MESSAGE))).to.contain('From the web app')
    })
  }

  it('where it names no thread: nothing of the chat', async () => {
    expect(await around('answered', {})).to.deep.equal([])
  })
})
