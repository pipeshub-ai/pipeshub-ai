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
  let token = 0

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

  const asked = async (event: 'message' | 'app_mention', more: object[] = [], botUserId: string | null = 'U0BOT', identity: object | null = { ok: true, user_id: 'U0BOT', bot_id: 'B1', team_id: 'T0HOME' }): Promise<string> => {
    const earlier = { messages: [{ user: 'U0PERSON', text: 'The price is 40.', ts: '1.0' }, ...more] }
    const client = {
      users: { info: sinon.stub().resolves({ user: { id: 'U0PERSON', team_id: 'T0HOME', profile: { email: 'linked@example.com' } } }) },
      chat: { postMessage: sinon.stub().resolves({ ts: '3.0' }), update: sinon.stub().resolves({}) },
      apiCall: sinon.stub().callsFake(async (method: string) => (method === 'conversations.replies' ? earlier : method === 'auth.test' ? (identity ?? Promise.reject(new Error('not now'))) : { ok: true })),
    }
    const said = { type: event, user: 'U0PERSON', channel: event === 'message' ? 'D1' : 'C1', ts: '2.0', thread_ts: '1.0', text: 'And now?' }
    await runWithSlackRequestContext({ ...BOT, botToken: `xoxb-${++token}` } as never, () =>
      handlers[event]!({ message: said, event: said, client, context: { teamId: 'T0HOME', botUserId } }),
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
  const own = { user: 'U0BOT', bot_id: 'B1', text: '', ts: '1.5', blocks: [{ type: 'markdown', text: 'It was 41.' }] }
  const others = { user: 'U0OTHER', bot_id: 'B2', text: 'It was 42.', ts: '1.6' }

  for (const known of [true, false])
    it(`in a channel: the bot's own earlier answer, which is blocks alone, ${known ? 'as' : 'also where'} Bolt ${known ? 'says' : 'does not say'} who the bot is`, async () => {
      const query = await asked('app_mention', [own, others], known ? 'U0BOT' : null)
      expect(query).to.contain('Assistant: It was 41.').and.to.contain('Bot (B2): It was 42.')
    })

  it('in a channel, while Slack does not tell who the bot is: no other bot is taken for it, and its answers without text are left out', async () => {
    const query = await asked('app_mention', [own, others], null, null)
    expect(query).to.contain('Bot (B2): It was 42.').and.to.not.contain('Assistant').and.to.not.contain('It was 41.')
    expect(typedQuestion(query)).to.equal('And now?')
  })
})
