/// <reference types="mocha" />
import 'reflect-metadata'
import axios from 'axios'
import { expect } from 'chai'
import sinon from 'sinon'
import app from '../../../src/integrations/slack-bot/src/slackApp'
import { runWithSlackRequestContext } from '../../../src/integrations/slack-bot/src/botRegistry'
import { installSlackBotEdition, resetSlackBotEditionForTests } from '../../../src/integrations/slack-bot/src/edition'
import { RedisConnectionProviderFactory } from '../../../src/libs/services/redis/connectionProviderFactory'
import { ConfigService } from '../../../src/modules/tokens_manager/services/cm.service'
import { typedQuestion } from '../../../src/libs/utils/thread-text'

/** What the bot asks PipesHub for a message, through the handlers it registers with Slack. */

const BOT = { botToken: 'xoxb-1', signingSecret: 's', botId: 'cfg-1', teamId: 'T0HOME', agentId: null }
const IDENTITY = '/internal/slack-bot/identity'

type Handler = (args: Record<string, unknown>) => Promise<void>

describe('slack-bot: what a message asks, with earlier messages in its thread', () => {
  const handlers: Record<string, Handler> = {}
  let post: sinon.SinonStub
  let errors: sinon.SinonStub

  before(() => {
    const boot = sinon.createSandbox()
    const index = require.resolve('../../../src/integrations/slack-bot/src/index')
    // The bot's own start waits here for ever: nothing connects and nothing listens.
    boot.stub(RedisConnectionProviderFactory, 'ensureProviderModuleLoaded').returns(new Promise(() => undefined))
    boot.stub(app, 'message').callsFake(((handler: Handler) => { handlers.message = handler }) as never)
    boot.stub(app, 'event').callsFake(((name: string, handler: Handler) => { handlers[name] = handler }) as never)
    try {
      delete require.cache[index]
      require(index)
    } finally {
      delete require.cache[index]
      boot.restore()
    }
  })

  beforeEach(() => {
    sinon.stub(ConfigService, 'getInstance').returns({ getScopedJwtSecret: async () => 'scoped-secret' } as never)
    errors = sinon.stub(console, 'error')
    installSlackBotEdition({
      orgOfBot: async () => '6abf35278cf29be1a243f0aa',
      threadRepository: { getConversationId: async () => null } as never,
    })
    post = sinon.stub(axios, 'post').callsFake(async (url: string) => {
      if (url.endsWith(IDENTITY)) return { data: { linked: true, email: 'linked@example.com', fullName: null } }
      throw new Error('the backend is not part of this test')
    })
  })

  afterEach(() => {
    sinon.restore()
    resetSlackBotEditionForTests()
  })

  const asked = async (event: 'message' | 'app_mention'): Promise<string> => {
    const earlier = { messages: [{ user: 'U0PERSON', text: 'The price is 40.', ts: '1.0' }] }
    const client = {
      users: { info: sinon.stub().resolves({ user: { id: 'U0PERSON', team_id: 'T0HOME', profile: { email: 'linked@example.com' } } }) },
      chat: { postMessage: sinon.stub().resolves({ ts: '3.0' }), update: sinon.stub().resolves({}) },
      apiCall: sinon.stub().callsFake(async (method: string) => (method === 'conversations.replies' ? earlier : { ok: true })),
    }
    const said = { type: event, user: 'U0PERSON', channel: event === 'message' ? 'D1' : 'C1', ts: '2.0', thread_ts: '1.0', text: 'And now?' }
    await runWithSlackRequestContext(BOT as never, () =>
      handlers[event]!({ message: said, event: said, client, context: { teamId: 'T0HOME', botUserId: 'U0BOT' } }),
    )
    const turns = post.args.filter(([url]) => !String(url).endsWith(IDENTITY))
    expect(turns, JSON.stringify([errors.args.map(String), client.apiCall.args])).to.have.length(1)
    return (turns[0]![1] as { query: string }).query
  }

  it('in a direct message: what was typed, and nothing of the thread', async () => {
    expect(await asked('message')).to.equal('And now?')
  })

  it('in a channel: the thread beside it, from which what was typed can be told', async () => {
    const query = await asked('app_mention')
    expect(query).to.contain('The price is 40.')
    expect(typedQuestion(query)).to.equal('And now?')
  })
})
