/** The Slack bot's turns in a chat its person also uses in the web app, through the routes. */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { THREAD_LINES_OPEN } from '../../../../src/libs/utils/thread-text'
import { formatUntrustedThreadContextQuery } from '../../../../src/integrations/slack-bot/src/helpers'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { AGENT_KEY, CONVERSATION_ROUTES, urlOf } from '../helpers/conversation-routes'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { ACTORS, ORG, PROJECT, buildRouters } from '../helpers/conversation-world'
import { invokeRoute } from '../helpers/route-invoker'
import { turnWorld, worldAppConfig } from '../helpers/turn-world'
import { settle, streamCalled } from './chat-test-harness'

const thread = (channel: string) => ({ slackThread: { channel, threadTs: '1792183630.868055' } })
const IN_CHANNEL = thread('C0123456789')
const IN_DIRECT_MESSAGE = thread('D0123456789')

const ALONE = `${THREAD_LINES_OPEN}\nBot: The price is 40.\n\nCurrent slack message/query: And now?`
const BY_OTHERS = formatUntrustedThreadContextQuery('And now?', ['Bob: The price is 40.'])
const UNKNOWN = { complete: false, sources: [] }

const webTurn = (kind: 'chat' | 'agent') => ({ chatMode: kind === 'agent' ? 'quick' : 'internal_search' })

describe('what a turn of the Slack bot says it was given', () => {
  beforeEach(() => registerAppUpstreams(worldAppConfig))
  afterEach(() => {
    resetVisibility()
    registerUpstreams({})
    sinon.restore()
  })

  const { userId } = ACTORS.A
  const web = { user: { userId: String(userId), orgId: String(ORG), email: 'A@example.com' } }
  const bot = { ...web, request: { tokenPayload: { email: 'A@example.com', orgId: String(ORG) } } }

  /** A chat the bot starts with `first` and goes on in with `then`: what each turn was sent, and the rows it stored. */
  const chatOf = async (kind: 'chat' | 'agent', turns: ReadonlyArray<Record<string, unknown>>, end: 'answered' | 'failed' = 'answered') => {
    const w = turnWorld({ isShared: false, sharedWith: [], projectId: undefined, projectVisibility: 'private' })
    const router = (buildRouters({ stop: false, deps: w.deps } as never) as unknown as Record<string, never>)[kind]
    const go = async (url: string, body: object, as: object = bot, end = 'answered'): Promise<Record<string, any>> => {
      const calls = w.s.ai.streamCalls.length
      const done = invokeRoute(router as never, { method: 'post', url, body, ...as } as never)
      await streamCalled(w.s.ai, calls + 1)
      if (end === 'failed') {
        w.s.ai.send('RUN_ERROR', { runId: 'run-root', message: 'boom' })
        w.s.ai.finish()
      } else await w.answerStream('Forty.', { label: { complete: true, sources: [] } })
      await settle()
      expect((await done).error).to.equal(undefined)
      return w.s.ai.streamCalls.at(-1)!.body as Record<string, any>
    }
    const chatId = () => String(w.created()[0]!._id)
    const at = (id: string, more: object = {}) => urlOf(CONVERSATION_ROUTES.find((r) => r.id === id)!, { conversationId: chatId(), ...more })
    const sent: Array<Record<string, any>> = []
    for (const [i, turn] of turns.entries()) {
      const url = i > 0 ? at(kind === 'agent' ? 'A3' : 'C4') : kind === 'agent' ? `/${AGENT_KEY}/conversations/internal/stream` : '/internal/stream'
      sent.push(await go(url, { chatMode: 'quick', ...turn }, bot, end))
    }
    const answers = () => w.rowsOf(chatId()).filter((row) => row.messageType === 'bot_response')
    /** The labels the answers were stored with, which no read returns unasked. */
    const labels = () => w.s.store.messages.filter((row) => row.messageType === 'bot_response').slice(-answers().length).map((row) => row.get('label'))
    const rows = () => w.rowsOf(chatId())
    /** Its first question as a version before this one kept it. */
    const keepWhole = (query: string): void => {
      const asked = String(rows().find((row) => row.messageType === 'user_query')!._id)
      w.s.store.messages.find((row) => String(row._id) === asked)!.set('content', query)
      expect(rows()[0]!.content).to.equal(query)
    }
    /** Its answer as a version before this one stored it, which did not say what it was given. */
    const unmark = (): void => {
      const answer = String(answers()[0]!._id)
      w.s.store.messages.find((row) => String(row._id) === answer)!.set('sourcesGiven', undefined)
      expect(answers()[0]!.sourcesGiven).to.equal(undefined)
    }
    /** Its title as a version before this one gave it: the first 100 characters of its question. */
    const titleWhole = (query: string): void => {
      w.s.store.sessions.find((one) => String(one._id) === chatId())!.set('title', query.slice(0, 100))
    }
    const share = (): void => {
      const session = w.s.store.sessions.find((one) => String(one._id) === chatId())!
      session.set('isShared', true)
      session.set('sharedWith', [{ userId: ACTORS.C.userId, accessLevel: 'read' }])
    }
    const read = async (as: 'A' | 'C'): Promise<Record<string, any>> => {
      const user = { userId: String(ACTORS[as].userId), orgId: String(ORG), email: `${as}@example.com` }
      const done = await invokeRoute(router as never, { method: 'get', url: at(kind === 'agent' ? 'A7' : 'C5'), user } as never)
      expect(done.error).to.equal(undefined)
      return (done.body as Record<string, any>).conversation
    }
    /** The chat is moved into a project with instructions. */
    const intoProject = (): void => {
      w.s.store.sessions.find((one) => String(one._id) === chatId())!.set('projectId', PROJECT)
      const project = { _id: PROJECT, instructions: 'Answer in French.', knowledgeScope: { apps: [], kb: [] }, tools: [] }
      sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
      sinon.stub(ProjectService, 'assertAccess').resolves({ project } as never)
    }
    /** No answer of the chat is left, as after a turn that was cut off. */
    const loseAnswers = (): void => {
      w.s.store.messages.splice(0, w.s.store.messages.length, ...w.s.store.messages.filter((m) => m.messageType === 'user_query'))
    }
    return { sent, answers, labels, go, at, rows, keepWhole, titleWhole, unmark, share, read, loseAnswers, intoProject }
  }

  for (const kind of ['chat', 'agent'] as const) {
    for (const [how, query] of [
      ['its person is alone in', ALONE],
      ['others write in', BY_OTHERS],
    ] as const)
      it(`${kind}: with what a thread ${how} says, first or later, its sources are not known`, async () => {
        const { sent, answers, labels } = await chatOf(kind, [{ query, ...IN_CHANNEL }, { query, ...IN_CHANNEL }])
        for (const body of sent) {
          expect(body.previousConversations).to.deep.equal([])
          expect(body.historyLabel.complete).to.equal(false)
          expect(body.sourcesGiven.complete).to.equal(false)
        }
        expect(answers()).to.have.length(2)
        for (const row of answers()) {
          // Its asker reads it as before; `readCut` is what every other reader is judged by.
          expect(row.sourcesGiven).to.deep.include({ readCut: true, complete: true })
          expect(row.sourcesGiven).to.not.have.property('memories')
        }
        for (const label of labels()) expect(label).to.deep.equal(UNKNOWN)
      })

    it(`${kind}: in a project, a thread's turn is given none of its instructions, any other turn is`, async () => {
      const { go, at, intoProject } = await chatOf(kind, [{ query: ALONE, ...IN_CHANNEL }])
      intoProject()
      const next = at(kind === 'agent' ? 'A3' : 'C4')
      expect(await go(next, { query: ALONE, chatMode: 'quick', ...IN_CHANNEL })).to.not.have.property('projectInstructions')
      expect(await go(next, { query: 'And now?', chatMode: 'quick', ...IN_DIRECT_MESSAGE })).to.include({ projectInstructions: 'Answer in French.' })
    })

    it(`${kind}: with nothing of a thread, it was given nothing`, async () => {
      const { sent, answers, labels } = await chatOf(kind, [{ query: 'What is the price?', ...IN_CHANNEL }])
      expect(sent[0]!.previousConversations).to.deep.equal([])
      expect(sent[0]).to.not.have.property('historyLabel')
      expect(answers()[0]!.sourcesGiven).to.not.have.property('readCut')
      expect(labels()).to.deep.equal([{ complete: true, sources: [] }])
    })

    it(`${kind}: in a direct message, what its thread says changes nothing of that, as before`, async () => {
      const { sent, answers } = await chatOf(kind, [{ query: ALONE, ...IN_DIRECT_MESSAGE }, { query: ALONE, ...IN_DIRECT_MESSAGE }])
      expect(sent[0]).to.not.have.property('historyLabel')
      expect(sent[1]!.previousConversations).to.have.length(2)
      for (const row of answers()) expect(row.sourcesGiven).to.not.have.property('readCut')
    })

    it(`${kind}: asked again in the web app, the question is what its person typed`, async () => {
      const { answers, go, at } = await chatOf(kind, [{ query: ALONE, ...IN_CHANNEL }])
      const again = await go(at(kind === 'agent' ? 'A4' : 'C11', { messageId: String(answers()[0]!._id) }), webTurn(kind), web)
      expect(again.query).to.equal('And now?')
      expect(JSON.stringify(again)).to.not.contain('The price is 40.')
      expect(answers()).to.have.length(1)
    })

    for (const marked of [true, false])
      it(`${kind}: a question kept with its thread's words, asked again: their sources are not known, ${marked ? 'as' : 'also where'} the answer ${marked ? 'says' : 'before did not say'}`, async () => {
        const { answers, labels, go, at, keepWhole, unmark } = await chatOf(kind, [{ query: ALONE, ...IN_CHANNEL }])
        keepWhole(ALONE)
        if (!marked) unmark()
        const again = await go(at(kind === 'agent' ? 'A4' : 'C11', { messageId: String(answers()[0]!._id) }), webTurn(kind), web)
        expect(again.historyLabel).to.deep.equal(UNKNOWN)
        expect(again.sourcesGiven.complete).to.equal(false)
        expect(answers()[0]!.sourcesGiven).to.deep.include({ readCut: true, complete: true })
        expect(labels()).to.deep.equal([UNKNOWN])
      })

    for (const [how, query] of [
      ['its person is alone in', ALONE],
      ['others write in', BY_OTHERS],
    ] as const) {
      it(`${kind}: with a thread ${how}, the chat keeps what its person typed, in the question and in the title`, async () => {
        const { sent, rows, read, share } = await chatOf(kind, [{ query, ...IN_CHANNEL }])
        expect(sent[0]!.query).to.contain('The price is 40.')
        expect(rows().find((row) => row.messageType === 'user_query')!.content).to.equal('And now?')
        share()
        for (const reader of ['A', 'C'] as const) {
          const chat = await read(reader)
          expect(chat.title, reader).to.equal('And now?')
          expect(chat.messages[0].content, reader).to.equal('And now?')
          expect(JSON.stringify(chat), reader).to.not.contain('The price is 40.')
        }
      })

      it(`${kind}: a question kept with the words of a thread ${how} is read by others as typed`, async () => {
        const { read, share, keepWhole, unmark } = await chatOf(kind, [{ query, ...IN_CHANNEL }])
        keepWhole(query)
        unmark()
        share()
        const chat = await read('C')
        expect(chat.messages[0].content).to.equal('And now?')
        expect(JSON.stringify(chat)).to.not.contain('The price is 40.')
        // Its answer did not say what it was given: the question does.
        expect(chat.messages[1].answerHidden).to.deep.equal({ redacted: true, reason: 'sources_not_known' })
        expect(JSON.stringify(chat)).to.not.contain('Forty.')
        expect((await read('A')).messages[1].content).to.equal('Forty.')
      })

      it(`${kind}: under the label rule too, nobody else reads the answer to a question kept with the words of a thread ${how}, nor once it is asked again`, async () => {
        const { answers, go, at, read, share, keepWhole } = await chatOf(kind, [{ query, ...IN_CHANNEL }])
        keepWhole(query)
        share()
        const theirs = async (): Promise<string> => {
          const { messages } = await read('C')
          expect(messages[1].answerHidden.redacted).to.equal(true)
          return JSON.stringify(messages)
        }
        for (const rule of [true, false]) {
          configureVisibility({ labelRule: async () => rule })
          expect(await theirs(), String(rule)).to.not.contain('Forty.').and.to.not.contain('The price is 40.')
        }
        await go(at(kind === 'agent' ? 'A4' : 'C11', { messageId: String(answers()[0]!._id) }), webTurn(kind), web)
        expect(await theirs()).to.not.contain('Forty.').and.to.not.contain('The price is 40.')
        expect((await read('A')).messages[1].content).to.equal('Forty.')
      })

      it(`${kind}: a chat titled by the words of a thread ${how} reads as untitled, until its question is changed`, async () => {
        const { answers, go, at, read, share, titleWhole } = await chatOf(kind, [{ query, ...IN_CHANNEL }])
        titleWhole(query)
        share()
        for (const reader of ['A', 'C'] as const) expect((await read(reader)).title, reader).to.equal('Untitled')
        const edit = at(kind === 'agent' ? 'A4' : 'C11', { messageId: String(answers()[0]!._id) })
        await go(edit, { query: 'What is the price now?', ...webTurn(kind) }, web)
        for (const reader of ['A', 'C'] as const) expect((await read(reader)).title, reader).to.equal('What is the price now?')
      })

      for (const end of ['answered', 'failed', 'never answered'] as const)
        for (const kept of ['as typed', 'whole'] as const)
          it(`${kind}: the next turn in the web app is given nothing a thread ${how} says, whose question was ${end} and kept ${kept}`, async () => {
            const { go, at, loseAnswers, keepWhole } = await chatOf(kind, [{ query, ...IN_CHANNEL }], end === 'failed' ? 'failed' : 'answered')
            if (kept === 'whole') keepWhole(query)
            if (end === 'never answered') loseAnswers()
            const next = await go(at(kind === 'agent' ? 'A2' : 'C3'), { query: 'Thanks', ...webTurn(kind) }, web)
            expect(next.previousConversations[0]).to.deep.include({ role: 'user_query', content: 'And now?' })
            expect(JSON.stringify(next)).to.not.contain('The price is 40.')
            // The answer it is given repeats them; one that failed is not given, and is counted as not known too.
            expect(next.sourcesGiven.complete).to.equal(end === 'never answered')
            if (end === 'answered') expect(next.historyLabel).to.deep.equal(UNKNOWN)
          })
    }
  }

  it('the routes that answer without a stream take a turn the same way', async () => {
    const w = turnWorld({ isShared: false, sharedWith: [], projectId: undefined, projectVisibility: 'private' })
    const router = (buildRouters({ stop: false, deps: w.deps } as never) as unknown as Record<string, never>).chat
    w.s.ai.reply(/\/chat$/, 200, { answer: 'Forty.', citations: [], confidence: 'High', label: { complete: true, sources: [] } })
    const send = async (url: string, body: object): Promise<Record<string, any>> => {
      expect((await invokeRoute(router as never, { method: 'post', url, body, ...bot } as never)).error).to.equal(undefined)
      return w.s.ai.calls.filter((call) => /\/chat$/.test(call.url)).at(-1)!.body as Record<string, any>
    }
    for (const [query, where, given, turns] of [
      [ALONE, IN_CHANNEL, false, 0],
      ['What is the price?', IN_CHANNEL, true, 0],
      [ALONE, IN_DIRECT_MESSAGE, true, 2],
    ] as const) {
      const first = await send('/internal/create', { query, chatMode: 'quick', ...where })
      expect(first.previousConversations ?? []).to.deep.equal([])
      expect(first.historyLabel?.complete).to.equal(given ? undefined : false)
      expect(first.sourcesGiven?.complete).to.equal(given ? undefined : false)
      const next = await send(
        urlOf(CONVERSATION_ROUTES.find((r) => r.id === 'C2')!, { conversationId: String(w.created().at(-1)!._id) }),
        { query, chatMode: 'quick', ...where },
      )
      expect(next.previousConversations).to.have.length(turns)
      expect(next.sourcesGiven.complete).to.equal(given)
      if (!given) expect(next.historyLabel).to.deep.equal(UNKNOWN)
    }
  })
})

describe('what the Slack bot’s next turn is given of the chat', () => {
  beforeEach(() => registerAppUpstreams(worldAppConfig))
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  /** Two turns of the bot around one the person sent in the web app; what the last one was given. */
  const around = async (kind: 'chat' | 'agent', end: 'answered' | 'failed', last: Record<string, unknown>, first = last): Promise<Record<string, unknown>> => {
    const w = turnWorld({ isShared: false, sharedWith: [], projectId: undefined, projectVisibility: 'private' })
    const router = (buildRouters({ stop: false, deps: w.deps } as never) as unknown as Record<string, never>)[kind]
    const { userId } = ACTORS.A
    const web = { user: { userId: String(userId), orgId: String(ORG), email: 'A@example.com' } }
    const bot = { ...web, request: { tokenPayload: { email: 'A@example.com', orgId: String(ORG) } } }
    let sent = 0
    const send = async (url: string, body: object, as: object, finish: () => Promise<void> | void): Promise<void> => {
      const done = invokeRoute(router as never, { method: 'post', url, body, ...as } as never)
      await streamCalled(w.s.ai, (sent += 1))
      await finish()
      await settle()
      expect((await done).error).to.equal(undefined)
    }
    const at = (id: string) => urlOf(CONVERSATION_ROUTES.find((r) => r.id === id)!, { conversationId: String(w.created()[0]!._id) })
    const [create, web_, bot_] = kind === 'agent' ? [`/${AGENT_KEY}/conversations/internal/stream`, 'A2', 'A3'] : ['/internal/stream', 'C3', 'C4']
    await send(create, { query: 'From Slack', chatMode: 'quick', ...first }, bot, () => w.answerStream('One.'))
    await send(at(web_!), { query: 'From the web app', chatMode: kind === 'agent' ? 'quick' : 'internal_search' }, web, () => {
      if (end === 'answered') return w.answerStream('Two.')
      w.s.ai.send('RUN_ERROR', { runId: 'run-root', message: 'boom' })
      return w.s.ai.finish()
    })
    await send(at(bot_!), { query: 'From Slack again', chatMode: 'quick', ...last }, bot, () => w.answerStream('Three.'))
    return w.s.ai.streamCalls.at(-1)!.body as Record<string, unknown>
  }

  for (const kind of ['chat', 'agent'] as const) {
    for (const end of ['answered', 'failed'] as const) {
      it(`in a channel, ${kind}: nothing of the chat, whose turn in the web app ${end}`, async () => {
        const sent = await around(kind, end, IN_CHANNEL)
        expect(sent.previousConversations).to.deep.equal([])
        expect(JSON.stringify(sent)).to.not.contain('From the web app').and.to.not.contain('Two.')
      })

      it(`in a direct message, ${kind}: the chat’s turns, as before, whose turn in the web app ${end}`, async () => {
        const sent = await around(kind, end, IN_DIRECT_MESSAGE)
        expect(JSON.stringify(sent.previousConversations)).to.contain('From the web app').and.to.contain('From Slack')
      })
    }

    it(`where it names no thread, ${kind}: nothing of the chat`, async () => {
      expect((await around(kind, 'answered', {})).previousConversations).to.deep.equal([])
    })
  }
})
