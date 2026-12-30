/// <reference types="mocha" />
import 'reflect-metadata'
import axios from 'axios'
import { expect } from 'chai'
import { PassThrough } from 'stream'
import sinon from 'sinon'
import app from '../../../src/integrations/slack-bot/src/slackApp'
import { runWithSlackRequestContext } from '../../../src/integrations/slack-bot/src/botRegistry'
import { installSlackBotEdition, resetSlackBotEditionForTests } from '../../../src/integrations/slack-bot/src/edition'
import { RedisConnectionProviderFactory } from '../../../src/libs/services/redis/connectionProviderFactory'
import { ConfigService } from '../../../src/modules/tokens_manager/services/cm.service'
import { REMOVED_MESSAGE, SLACK_STREAM_MESSAGE_CHAR_LIMIT } from '../../../src/integrations/slack-bot/src/helpers'
import * as finishedAnswers from '../../../src/integrations/slack-bot/src/utils/finished-answer'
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

  describe('streamed text of an answer that starts again, where Slack refuses to delete it the first time', () => {
    const frame = (type: string, data: object = {}): string => `event: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`
    const words = (delta: string) => frame('TEXT_MESSAGE_CONTENT', { delta })
    const again = frame('CUSTOM', { name: 'message_discarded', value: {} })
    const saved = { messageType: 'bot_response', content: 'The saved answer.', citations: [] }
    const finished = frame('RUN_FINISHED', { result: { conversation: { _id: 'c1', messages: [saved] } } })
    const failed = frame('RUN_ERROR', { message: 'It failed.' })

    /**
     * The thread as Slack holds it, by message. Refused are the first `refusals` deletes and the first `unended` ends of a
     * stream; every delete and change of a message whose stream is open; and with `isFixed` every change.
     */
    const thread = (refusals: number, { isFixed = false, unended = 0 } = {}) => {
      const open = new Set<string>()
      const changes: unknown[] = []
      const shown = new Map<string, string>()
      let n = 0
      let deletes = 0
      const put = ({ ts = `m-${(n += 1)}`, text = '', blocks }: { ts?: string; text?: string; blocks?: unknown[] }) => {
        shown.set(ts, blocks?.length ? JSON.stringify(blocks) : text)
        return Promise.resolve({ ok: true, ts })
      }
      const apiCall = async (method: string, { ts, markdown_text: text = '' }: { ts?: string; markdown_text?: string } = {}) => {
        if (method === 'chat.startStream') {
          const started = await put({ text })
          open.add(started.ts)
          return started
        }
        if (method === 'chat.stopStream') {
          if ((unended -= 1) >= 0) throw new Error('not ended')
          open.delete(ts!)
        }
        if (method === 'chat.appendStream') shown.set(ts!, `${shown.get(ts!)}${text}`)
        if (method === 'chat.delete' && ((deletes += 1) <= refusals || open.has(ts!))) throw Object.assign(new Error('refused'), { data: { error: 'internal_error' } })
        if (method === 'chat.delete') shown.delete(ts!)
        return { ok: true }
      }
      const backend = new PassThrough()
      post.callsFake(async (url: string) => (url.endsWith(IDENTITY) ? { data: { linked: true, email: 'linked@example.com', fullName: null } } : { data: backend }))
      const update = async (change: { ts: string; text?: string; blocks?: unknown[] }) => {
        if (isFixed || open.has(change.ts)) throw new Error('not changed')
        changes.push(change)
        return put(change)
      }
      const client = { users: { info: async () => ({ user: { id: 'U0PERSON', team_id: 'T0HOME', profile: {} } }) }, chat: { postMessage: put, update }, apiCall }
      const message = { type: 'message', user: 'U0PERSON', channel: 'D1', ts: '2.0', text: 'And now?' }
      const done = runWithSlackRequestContext({ ...BOT, botToken: `xoxb-${++token}` } as never, () =>
        handlers.message!({ message, client, context: { teamId: 'T0HOME', botUserId: 'U0BOT' } }),
      )
      const all = () => [...shown.values()].join('\n')
      const until = async (holds: () => boolean) => {
        for (let i = 0; i < 300 && !holds(); i += 1) await new Promise((resolve) => setTimeout(resolve, 10))
        expect(holds(), all()).to.equal(true)
      }
      return { backend, all, until, done, changes, deletes: () => deletes }
    }
    const count = (text: string, part: string) => text.split(part).length - 1
    const line = `First words. ${'x'.repeat(80)}\n`
    const long = line.repeat(Math.ceil((SLACK_STREAM_MESSAGE_CHAR_LIMIT * 1.5) / line.length))

    for (const [how, frames, says] of [
      ['another text follows', [words('Another try. '), finished], 'The saved answer.'],
      ['no text follows', [finished], 'The saved answer.'],
      ['the run fails', [failed], 'It failed.'],
    ] as const)
      it(`is gone when the run ends and ${how}`, async () => {
        const { backend, all, until, done } = thread(1)
        backend.write(words('First words. '))
        await until(() => all().includes('First words.'))
        backend.end([again, ...frames].join(''))
        await done
        expect(all()).to.not.include('First words.')
        expect(count(all(), says), all()).to.equal(1)
      })

    for (const [reason, isGone] of [['no_longer_accessible', true], ['access_check_unavailable', false]] as const)
      it(`${isGone ? 'goes' : 'stays'} while the run goes on, where its state says ${reason}`, async () => {
        const { backend, all, until, done } = thread(0)
        backend.write(words('First words. '))
        await until(() => all().includes('First words.'))
        backend.write(frame('STATE_DELTA', { delta: [{ op: 'add', path: '/answerHidden', value: { redacted: true, reason } }] }))
        if (isGone) await until(() => !all().includes('First words.'))
        else {
          backend.write(words('And more. '))
          await until(() => all().includes('And more.'))
          expect(all()).to.include('First words.')
        }
        backend.end(finished)
        await done
        expect(count(all(), 'The saved answer.'), all()).to.equal(1)
      })

    const step = [words('The budget is 5 million. '), frame('TOOL_CALL_START', { toolCallId: 't1', toolCallName: 'search' }), frame('TOOL_CALL_RESULT', { toolCallId: 't1' })].join('')
    const lost = { redacted: true, reason: 'no_longer_accessible' }
    for (const [how, frames, isGone] of [
      ['its state says that a source was closed', [frame('STATE_DELTA', { delta: [{ op: 'add', path: '/answerHidden', value: lost }] })], true],
      ['it is dropped as a source was closed', [frame('CUSTOM', { name: 'message_discarded', value: { reason: lost.reason } })], true],
      ['a model call is tried again', [frame('CUSTOM', { name: 'message_discarded', value: { messageId: 'm1' } })], false],
    ] as const)
      it(`the text before a tool ${isGone ? 'goes from' : 'stays in'} the activity message where ${how}, then and at the end`, async () => {
        const { backend, all, until, done } = thread(0)
        backend.write(step)
        await until(() => all().includes('5 million'))
        backend.write([...frames, words('More words. ')].join(''))
        await until(() => all().includes('More words.'))
        if (isGone) await until(() => !all().includes('5 million'))
        backend.end(finished)
        await done
        expect(all().includes('5 million'), all()).to.equal(!isGone)
        expect(count(all(), 'The saved answer.'), all()).to.equal(1)
      })

    for (const refusals of [0, Infinity])
      it(`the text before a tool goes where only the saved answer says that it is hidden${refusals > 0 ? ', and Slack never deletes it' : ''}`, async () => {
        const { backend, all, until, done } = thread(refusals)
        backend.write(step)
        await until(() => all().includes('5 million'))
        const hidden = { ...saved, content: 'You can no longer open a source of it.', answerHidden: lost }
        backend.end(frame('RUN_FINISHED', { result: { conversation: { _id: 'c1', messages: [hidden] } } }))
        await done
        expect(all()).to.not.include('5 million')
        expect([count(all(), hidden.content), count(all(), REMOVED_MESSAGE)], all()).to.deep.equal([1, 0])
      })

    for (const [refused, which] of [[1, 'one'], [2, 'every one']] as const)
      it(`is gone when the run ends, for an answer over several messages with ${which} refused`, async () => {
        const { backend, all, until, done, deletes } = thread(refused)
        backend.write(words(long))
        await until(() => count(all(), 'First words.') === count(long, 'First words.'))
        backend.write(again)
        await until(() => deletes() === 2)
        backend.end([words('Another try. '), finished].join(''))
        await done
        expect(all()).to.not.include('First words.')
        expect(count(all(), 'The saved answer.'), all()).to.equal(1)
      })

    // The activity message is one of those that stay, unless the run fails: then it says so.
    for (const [how, first, frames, says, removed] of [
      ['another text follows', 'First words. ', [words('Another try. '), finished], 'The saved answer.', 2],
      ['the run fails', 'First words. ', [failed], 'It failed.', 1],
      ['the answer replaces the first of two messages', long, [finished], 'The saved answer.', 2],
      ['the answer replaces the only one', 'First words. ', [finished], 'The saved answer.', 1],
    ] as const)
      it(`says only that it was removed where Slack never deletes it: ${how}`, async () => {
        const { backend, all, until, done } = thread(Infinity)
        backend.write(words(first))
        await until(() => count(all(), 'First words.') === count(first, 'First words.'))
        backend.end([again, ...frames].join(''))
        await done
        expect(all()).to.not.include('First words.')
        expect([count(all(), says), count(all(), REMOVED_MESSAGE)], all()).to.deep.equal([1, removed])
      })

    const filesOnly = frame('RUN_FINISHED', { result: { conversation: { _id: 'c1', messages: [{ messageType: 'bot_response', content: '::artifact[plan.xlsx](record:rec-1){application/xlsx|rec-1|rec-1}', citations: [] }] } } })
    for (const [how, frames, says] of [
      ['another text follows', [words('Another try. '), finished], 'The saved answer.'],
      ['no text follows', [finished], 'The saved answer.'],
      ['the run fails', [failed], 'It failed.'],
      ['the answer is a file alone', [filesOnly], 'plan.xlsx'],
    ] as const)
      it(`is gone when the run ends, where Slack first refused to end its stream: ${how}`, async () => {
        const { backend, all, until, done } = thread(0, { unended: 1 })
        backend.write(words('First words. '))
        await until(() => all().includes('First words.'))
        backend.end([again, ...frames].join(''))
        await done
        expect(all()).to.not.include('First words.')
        expect([count(all(), says), count(all(), REMOVED_MESSAGE)], all()).to.deep.equal([1, 0])
      })

    it('says that it was removed also where Slack first refused to end its stream', async () => {
      const { backend, all, until, done, changes } = thread(Infinity, { unended: 1 })
      backend.write(words('First words. '))
      await until(() => all().includes('First words.'))
      backend.end([again, failed].join(''))
      await done
      expect(all()).to.not.include('First words.')
      expect(changes.at(-1)).to.include({ text: REMOVED_MESSAGE }).and.to.have.property('blocks').that.deep.equals([])
    })

    it('the finished answer has a text beside its blocks, for notifications and screen readers', async () => {
      const { backend, all, until, done, changes } = thread(0)
      backend.write(words('First words. '))
      await until(() => all().includes('First words.'))
      backend.end(finished)
      await done
      expect(changes.at(-1)).to.include({ text: 'The saved answer.' }).and.to.have.property('blocks').that.has.length(1)
    })

    it('is only logged where Slack neither deletes nor changes it, and the answer still comes', async () => {
      const { backend, all, until, done } = thread(Infinity, { isFixed: true })
      backend.write(words('First words. '))
      await until(() => all().includes('First words.'))
      backend.end([again, finished].join(''))
      await done
      expect(count(all(), 'The saved answer.'), all()).to.equal(1)
      expect(errors.args.map(([what]) => what)).to.include('Error emptying Slack stream message:')
    })

    it('takes no error message with it when the answer cannot be put together', async () => {
      sinon.stub(finishedAnswers, 'finishedAnswer').rejects(new Error('It cannot be put together.'))
      const { backend, all, until, done } = thread(1)
      backend.write(words('First words. '))
      await until(() => all().includes('First words.'))
      backend.end([again, finished].join(''))
      await done
      expect(all()).to.not.include('First words.')
      expect(count(all(), 'It cannot be put together.'), all()).to.equal(1)
    })
  })
})
