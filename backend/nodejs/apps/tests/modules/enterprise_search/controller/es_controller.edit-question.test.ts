import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controllerModule from '../../../../src/modules/enterprise_search/controller/es_controller'
import * as searchUtils from '../../../../src/modules/enterprise_search/utils/utils'
import { getConversationRepository } from '../../../../src/libs/repositories/conversation'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { conversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { DETACHED_RUN_MAX_MS } from '../../../../src/modules/enterprise_search/utils/stream-lifecycle'
import * as askedAgain from '../../../../src/modules/enterprise_search/utils/question-asked-again'
import * as handOvers from '../../../../src/libs/repositories/conversation/hand-overs/mongo'
import * as turnRun from '../../../../src/modules/enterprise_search/services/conversation/turn/turn-run'
import { LeaseLostError } from '../../../../src/modules/enterprise_search/services/conversation/turn/run-lease'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { turnDeps } from '../helpers/turn-deps'
import { settle } from './chat-test-harness'
import { NOT_ALLOWED_TEXT, notAllowed, testAdminRefusals } from '../helpers/admin-refusals'
import { useAdminRefusals } from '../../../../src/modules/enterprise_search/utils/ai-stream'
import { ORG, OWNER, RUN, appConfig, delta, finalAnswer, startStream as startFlow, type Flow, type StreamHandler, asOwnerRequest } from './streaming-flows'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

const FIRST_QUESTION = 'What changed in the release?'

/** Replaced rows are retired, not deleted: they stay stored, emptied and stamped `removedAt`, and reads skip them. */
const isRetired = (m: Record<string, unknown>): boolean => m.removedAt != null

/** `startStream`, with `messages()` showing the rows a reader of the chat would see. */
const startStream: typeof startFlow = async (...args) => {
  const run = await startFlow(...args)
  const stored = run.messages
  return { ...run, messages: () => stored().filter((m) => !isRetired(m)) }
}

/** A regenerate of the last answer, with the edit the user typed and the state the chat was in. */
const CARD_ANSWERS = 'User selections:\n1. "What do you enjoy?" → Pop'

/** How the last turn was saved: a plain answer, or a question card that was answered. */
type Turn = 'plain' | 'card' | 'card-on-reply' | 'card-after-approval' | 'card-without-question'

const FILE_A = { recordId: 'rec-a', recordName: 'a.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v-a' }
const FILE_B = { recordId: 'rec-b', recordName: 'b.png', mimeType: 'image/png', extension: 'png', virtualRecordId: 'v-b' }

function editFlow(options: {
  edit?: string
  title?: string
  earlierTurn?: boolean
  /** A system line stored first: a notice about the chat, not a question or an answer. */
  systemLineBefore?: boolean
  /**
   * A note stored before the last question, in its words: a message to people that asks the AI nothing. It is the
   * chat's first message, so the question after it is not.
   */
  noteBefore?: boolean
  turn?: Turn
  /** What the last question says; defaults to FIRST_QUESTION. */
  question?: string
  /** Files stored with the question. */
  storedFiles?: Array<typeof FILE_A>
  /** What the stored question says of who said it. */
  questionFields?: Record<string, unknown>
  /** Who put them there, where that is noted. */
  storedPutBy?: Array<{ recordId: string; userId: string }>
  /** Files the request sends; omitted sends none. */
  files?: Array<typeof FILE_A>
  /** A card turn the chat went through before the last question. */
  cardTurnBefore?: boolean
  /** A question asked after the last answer, that has none of its own. */
  unansweredQuestion?: string
  /** The card's answers sent a second time, after the reply to the first send. */
  answersSentTwice?: boolean | string
  /** A message added while the reply that asked the card was written. */
  addedBeforeCard?: string
  /** Whose the chat was until it was handed to the one who asks now. */
  handedOverFrom?: string
  /** Changed answers to the card, sent in place of an edit. */
  answers?: string
  /** The row asked again is an earlier failure, which a run that is ended writes over. */
  failed?: boolean
  /** A card (its saved result) on the answer just before the last question, which then may be typed as its reply. */
  cardBefore?: unknown
}): Flow {
  return {
    name: 'regenerateAnswers (edited question)',
    handler: (c) =>
      behindGuard(realGuards(), 'regenerate', c.regenerateAnswers(appConfig, turnDeps()) as StreamHandler) as StreamHandler,
    prepare: (store) => {
      const session = store.addSession({
        orgId: ORG,
        userId: OWNER,
        initiator: OWNER,
        title: options.title ?? FIRST_QUESTION,
        sessionType: 'chat',
      })
      if (options.systemLineBefore) {
        store.addMessage(session, { messageType: 'system', content: '' })
      }
      if (options.noteBefore) {
        store.addMessage(session, { messageType: 'note', content: options.question ?? FIRST_QUESTION })
      }
      if (options.earlierTurn) {
        store.addMessage(session, { messageType: 'user_query', content: 'An earlier question' })
        store.addMessage(session, { messageType: 'bot_response', content: 'An earlier answer.' })
      }
      if (options.cardTurnBefore) {
        store.addMessage(session, { messageType: 'user_query', content: 'An earlier card question' })
        store.addMessage(session, { messageType: 'bot_response', content: 'Which one do you enjoy?' })
        store.addMessage(session, {
          messageType: 'tool_call',
          content: '',
          tools: [{ toolName: 'ask_user_question', toolCallId: 'ask_0' }],
        } as never)
        store.addMessage(session, { messageType: 'user_query', content: CARD_ANSWERS })
        store.addMessage(session, { messageType: 'bot_response', content: 'An earlier answer.' })
      }
      if (options.cardBefore !== undefined) {
        store.addMessage(session, { messageType: 'user_query', content: 'Which region?' })
        store.addMessage(session, {
          messageType: 'bot_response',
          content: 'Which region do you mean?',
          tools: [{ toolName: 'ask_user_question', toolCallId: 'ask_0', toolResult: options.cardBefore }],
        } as never)
      }
      const turn = options.turn ?? 'plain'
      if (turn !== 'card-without-question') {
        store.addMessage(session, { messageType: 'user_query', content: options.question ?? FIRST_QUESTION, attachments: options.storedFiles ?? [], filesPutBy: options.storedPutBy, ...options.questionFields } as never)
      }
      if (turn !== 'plain') {
        // The card sits on the reply itself, or in a `tool_call` row of its own.
        store.addMessage(session, {
          messageType: 'bot_response',
          content: 'Which one do you enjoy?',
          ...(turn === 'card-on-reply' ? { tools: [{ toolName: 'ask_user_question' }] } : {}),
          ...(options.addedBeforeCard ? { parts: [{ type: 'user_input', content: options.addedBeforeCard, messageSeq: 1 }] } : {}),
        } as never)
        if (turn !== 'card-on-reply') {
          store.addMessage(session, {
            messageType: 'tool_call',
            content: '',
            tools: [{ toolName: 'ask_user_question', toolCallId: 'ask_1' }],
          } as never)
        }
        if (turn === 'card-after-approval') {
          store.addMessage(session, { messageType: 'user_query', content: 'Tool approval: allow once' })
          store.addMessage(session, {
            messageType: 'bot_response',
            content: 'Approved.',
            tools: [{ toolName: 'ask_user_question' }],
          } as never)
        }
        store.addMessage(session, { messageType: 'user_query', content: CARD_ANSWERS })
        if (options.answersSentTwice) {
          store.addMessage(session, { messageType: 'bot_response', content: 'Pop it is.' })
          store.addMessage(session, {
            messageType: 'user_query',
            content: typeof options.answersSentTwice === 'string' ? options.answersSentTwice : CARD_ANSWERS,
          })
        }
      }
      const bot = store.addMessage(session, { messageType: options.failed ? 'error' : 'bot_response', content: 'An older answer.' })
      if (options.unansweredQuestion) {
        store.addMessage(session, { messageType: 'user_query', content: options.unansweredQuestion })
      }
      if (options.handedOverFrom)
        sinon.stub(handOvers, 'handedOverChats').resolves(
          new Map([[String(session._id), { ownerId: String(OWNER), handedOver: [{ from: options.handedOverFrom, seq: session.get('nextSeq') as number }] }]]),
        )
      store.writes.length = 0
      return {
        params: { conversationId: String(session._id), messageId: String(bot._id) },
        body: {
          ...(options.edit === undefined ? {} : { query: options.edit }),
          ...(options.files === undefined ? {} : { attachments: options.files }),
          ...(options.answers === undefined ? {} : { answers: options.answers }),
        },
        existing: session,
        replacedMessageId: String(bot._id),
      }
    },
    aiPath: '/api/v1/chat/stream',
    agent: false,
    regenerate: true,
  }
}

const lastQuestion = (run: Awaited<ReturnType<typeof startStream>>) =>
  run.messages().filter((m) => m.messageType === 'user_query').at(-1)?.content

/** Whose words the last question holds, for the memory parts registry. */
const lastQuestionSaidBy = (run: Awaited<ReturnType<typeof startStream>>) =>
  (run.messages().filter((m) => m.messageType === 'user_query').at(-1)?.metadata as { partAuthorId?: string } | undefined)?.partAuthorId

const filesOf = (row: Record<string, unknown> | undefined): string[] =>
  ((row?.attachments as Array<{ recordId: string }> | undefined) ?? []).map((file) => file.recordId)
const lastQuestionPutBy = (run: Awaited<ReturnType<typeof startStream>>): unknown =>
  run.messages().filter((m) => m.messageType === 'user_query').at(-1)?.filesPutBy
const lastQuestionFiles = (run: Awaited<ReturnType<typeof startStream>>) =>
  filesOf(run.messages().filter((m) => m.messageType === 'user_query').at(-1))
const sentFiles = (run: Awaited<ReturnType<typeof startStream>>) =>
  filesOf(run.ai.streamCalls[0]?.body as Record<string, unknown>)

/** The titles the chat's own writes stored. The handler holds the store's document itself, so its title alone proves no write. */
const writtenTitles = (): unknown[] =>
  (ChatSession.updateOne as unknown as sinon.SinonStub)
    .getCalls()
    .map((call) => (call.args[1] as { $set?: { title?: unknown } } | undefined)?.$set?.title)
    .filter((title) => title !== undefined)

describe('es_controller editing the last question', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => registerUpstreams({}))

  afterEach(() => {
    sinon.restore()
  })

  it('asks the AI service the edited question and stores it with the new answer', async () => {
    const run = await startStream(editFlow({ edit: 'What changed in v2?' }), controllerModule, undefined, { wait: false })
    await settle()

    run.ai.send('TEXT_MESSAGE_CONTENT', delta('Two things.'))
    run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()

    expect(run.ai.streamCalls[0]?.url).to.equal('http://ai.test/api/v1/chat/stream')
    expect(JSON.stringify(run.ai.streamCalls[0])).to.contain('What changed in v2?')
    expect(lastQuestion(run)).to.equal('What changed in v2?')
    expect(lastQuestionSaidBy(run)).to.equal(String(OWNER))
    expect(run.answer()?.content).to.equal('Two things.')
  })

  it('leaves the edited question and its old answer out of the history it sends', async () => {
    const run = await startStream(editFlow({ edit: 'What changed in v2?', earlierTurn: true }), controllerModule, undefined, { wait: false })
    await settle()

    const history = JSON.stringify((run.ai.streamCalls[0]?.body as { previousConversations: unknown[] }).previousConversations)
    expect(history).to.contain('An earlier question')
    expect(history).to.contain('An earlier answer.')
    expect(history).to.not.contain(FIRST_QUESTION)
    expect(history).to.not.contain('An older answer.')
  })

  it('moves the chat title when the first question is edited', async () => {
    const run = await startStream(editFlow({ edit: 'What changed in v2?' }), controllerModule, undefined, { wait: false })
    await settle()

    run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()

    expect(run.conversation().title).to.equal('What changed in v2?')
    expect(writtenTitles()).to.deep.equal(['What changed in v2?'])
  })

  it('moves the chat title when only a system line comes before the first question', async () => {
    const run = await startStream(editFlow({ edit: 'What changed in v2?', systemLineBefore: true }), controllerModule, undefined, { wait: false })
    await settle()

    run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()

    expect(run.messages()[0]?.messageType).to.equal('system')
    expect(run.conversation().title).to.equal('What changed in v2?')
    expect(writtenTitles()).to.deep.equal(['What changed in v2?'])
  })

  for (const [label, edit] of [
    ['a regenerate', undefined],
    ['an edit that changes nothing', FIRST_QUESTION],
  ] as const) {
    it(`${label} of the first question asks for no title and writes none`, async () => {
      const rule = sinon.spy(conversationExtensions().turns, 'titleRule')
      const run = await startStream(editFlow({ edit }), controllerModule, undefined, { wait: false })
      await settle()

      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()

      expect(rule.callCount).to.equal(0)
      expect(run.conversation().title).to.equal(FIRST_QUESTION)
      expect(writtenTitles()).to.deep.equal([])
    })
  }

  it('keeps a title the user renamed', async () => {
    const run = await startStream(editFlow({ edit: 'What changed in v2?', title: 'Release notes' }), controllerModule, undefined, { wait: false })
    await settle()

    run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()

    expect(run.conversation().title).to.equal('Release notes')
    expect(writtenTitles()).to.deep.equal([])
    expect(lastQuestion(run)).to.equal('What changed in v2?')
  })

  it('keeps the title when a later question is edited', async () => {
    const run = await startStream(editFlow({ edit: 'What changed in v2?', earlierTurn: true }), controllerModule, undefined, { wait: false })
    await settle()

    run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()

    expect(run.conversation().title).to.equal(FIRST_QUESTION)
    expect(writtenTitles()).to.deep.equal([])
  })

  it('keeps the title when a later question is edited, with a system line before the first', async () => {
    const run = await startStream(
      editFlow({ edit: 'What changed in v2?', systemLineBefore: true, earlierTurn: true }),
      controllerModule,
      undefined,
      { wait: false },
    )
    await settle()

    run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()

    // The system line comes first, so only the earlier question shows this one is not the chat's first.
    expect(run.messages().slice(0, 3).map((m) => m.messageType)).to.deep.equal(['system', 'user_query', 'bot_response'])
    expect(lastQuestion(run)).to.equal('What changed in v2?')
    expect(run.conversation().title).to.equal(FIRST_QUESTION)
    expect(writtenTitles()).to.deep.equal([])
  })

  it('keeps the title when a note came before the question', async () => {
    const run = await startStream(editFlow({ edit: 'What changed in v2?', noteBefore: true }), controllerModule, undefined, { wait: false })
    await settle()

    run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()

    // The note says the question's words, so the title still matches the question: only the note being first keeps it.
    expect(run.messages()[0]).to.include({ messageType: 'note', content: FIRST_QUESTION })
    expect(lastQuestion(run)).to.equal('What changed in v2?')
    expect(run.conversation().title).to.equal(FIRST_QUESTION)
    expect(writtenTitles()).to.deep.equal([])
  })

  it('keeps the original question and title when the run fails', async () => {
    const run = await startStream(editFlow({ edit: 'What changed in v2?' }), controllerModule, undefined, { wait: false })
    await settle()

    run.ai.send('RUN_ERROR', { runId: RUN, message: 'The AI model is not responding right now.', code: 'stream_error' })
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()

    expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
    expect(run.conversation().title).to.equal(FIRST_QUESTION)
    expect(writtenTitles()).to.deep.equal([])
  })

  it('keeps the question, its answer and the title when the AI service refuses the run before it starts', async () => {
    useAdminRefusals(testAdminRefusals)
    try {
      const run = await startStream(editFlow({ edit: 'What changed in v2?' }), controllerModule, (ai) => {
        ai.refuseStream(403, notAllowed)
      })
      await run.res.ended
      await settle()

      const stored = run.messages().filter((m) => m.messageType === 'bot_response' || m.messageType === 'error')
      expect(stored.map((m) => m.messageType)).to.deep.equal(['bot_response'])
      expect(stored[0]?.content).to.not.equal(NOT_ALLOWED_TEXT)
      expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
      expect(run.conversation().title).to.equal(FIRST_QUESTION)
      expect(run.conversation().status).to.not.equal('Failed')
      expect(run.res.eventsOf('RUN_ERROR').map((e) => e.data.message)).to.deep.equal([NOT_ALLOWED_TEXT])
    } finally {
      useAdminRefusals(undefined)
    }
  })

  it('stores the edited question with the partial answer when the user leaves mid-answer', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const run = await startStream(editFlow({ edit: 'What changed in v2?', failed: true }), controllerModule, undefined, { wait: false })
    await settle()

    run.ai.send('TEXT_MESSAGE_CONTENT', delta('Two '))
    await settle()
    run.res.disconnect()
    await settle(10)
    asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
    await settle(20)

    expect(run.answer()?.content).to.equal('Two ')
    expect(run.answer()?.status).to.equal('stopped')
    expect(lastQuestion(run)).to.equal('What changed in v2?')
    expect(run.conversation().title).to.equal('What changed in v2?')
    expect(writtenTitles()).to.deep.equal(['What changed in v2?'])
  })

  it('puts the original question back when the partial answer of a stopped edit cannot be saved', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const run = await startStream(editFlow({ edit: 'What changed in v2?' }), controllerModule, undefined, { wait: false })
    await settle()
    sinon.stub(searchUtils, 'savePartialConversation').rejects(new Error('database down'))

    run.ai.send('TEXT_MESSAGE_CONTENT', delta('Two '))
    await settle()
    run.res.disconnect()
    await settle(10)
    asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
    await settle(20)

    expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
    expect(run.conversation().title).to.equal(FIRST_QUESTION)
    expect(writtenTitles()).to.deep.equal([])
  })

  it('keeps the original question when the user leaves before any answer text', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const run = await startStream(editFlow({ edit: 'What changed in v2?' }), controllerModule, undefined, { wait: false })
    await settle()

    run.res.disconnect()
    await settle(10)
    asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
    await settle(20)

    expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
    expect(run.conversation().title).to.equal(FIRST_QUESTION)
    expect(writtenTitles()).to.deep.equal([])
  })

  it('asks a card reply again with the decision and ids it was stored with, not the clock\'s', async () => {
    // The card it answered expired long ago: without the stored decision the AI service reads the text as a new request.
    const ids = [{ questionUuid: 'q-1', optionIds: ['opt_eu'] }]
    const run = await startStream(
      editFlow({ question: 'the European one', questionFields: { openCardReply: true, answers: ids } }),
      controllerModule, undefined, { wait: false },
    )
    await settle()
    run.ai.send('RUN_FINISHED', finalAnswer('Here is the European report.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()
    const body = run.ai.streamCalls[0]?.body as { query: string; openCardReply?: unknown; answers?: unknown }
    expect(body.query).to.equal('the European one')
    expect(body.openCardReply).to.equal(true)
    expect(body.answers).to.deep.equal(ids)
  })

  it('new files alone keep the stored decision and ids: the words are the ones stored', async () => {
    const ids = [{ questionUuid: 'q-1', optionIds: ['opt_eu'] }]
    const run = await startStream(
      editFlow({ question: 'the European one', questionFields: { openCardReply: true, answers: ids }, files: [FILE_A] }),
      controllerModule, undefined, { wait: false },
    )
    await settle()
    run.ai.send('RUN_FINISHED', finalAnswer('Here is the European report.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()
    const body = run.ai.streamCalls[0]?.body as { openCardReply?: unknown; answers?: unknown }
    expect(sentFiles(run)).to.deep.equal(['rec-a'])
    expect(body.openCardReply).to.equal(true)
    expect(body.answers).to.deep.equal(ids)
  })

  it('words that differ from the stored ones only by U+0000 keep the stored decision and ids, as both stores do', async () => {
    // Both stores compare the text without U+0000 and so keep the old decision: the AI service must be told the same.
    const ids = [{ questionUuid: 'q-1', optionIds: ['opt_eu'] }]
    const card = { name: 'ask_user_question', questions: [{ uuid: 'q-1', question: 'Which region?', options: [] }], expiresAt: '2001-01-01T00:00:00.000Z' }
    const run = await startStream(
      editFlow({ edit: 'the Euro\u0000pean one', question: 'the European one', questionFields: { openCardReply: true, answers: ids }, cardBefore: card }),
      controllerModule, undefined, { wait: false },
    )
    await settle()
    run.ai.send('RUN_FINISHED', finalAnswer('Here is the European report.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()
    const body = run.ai.streamCalls[0]?.body as { openCardReply?: unknown; answers?: unknown }
    expect(body.openCardReply).to.equal(true)
    expect(body.answers).to.deep.equal(ids)
  })

  for (const [when, expiresAt, open] of [
    ['has expired', '2001-01-01T00:00:00.000Z', false],
    ['is still open', '2099-01-01T00:00:00.000Z', true],
  ] as const) {
    it(`new words typed after a card that ${when} are decided now, sent and stored so`, async () => {
      const card = { name: 'ask_user_question', questions: [{ uuid: 'q-1', question: 'Which region?', options: [] }], expiresAt }
      const run = await startStream(
        editFlow({ edit: 'the Asian one', question: 'the European one', questionFields: { openCardReply: !open }, cardBefore: card }),
        controllerModule, undefined, { wait: false },
      )
      await settle()
      run.ai.send('RUN_FINISHED', finalAnswer('Here is the Asian report.'))
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()
      expect((run.ai.streamCalls[0]?.body as { openCardReply?: unknown }).openCardReply).to.equal(open)
      const stored = run.messages().filter((m) => m.messageType === 'user_query').at(-1) as { content?: unknown; openCardReply?: unknown }
      expect(stored.content).to.equal('the Asian one')
      expect(stored.openCardReply).to.equal(open)
    })
  }

  it('an edited question is asked with neither: its words are new', async () => {
    const run = await startStream(
      editFlow({ edit: 'What changed in v2?', question: 'the European one', questionFields: { openCardReply: true, answers: [{ questionUuid: 'q-1', optionIds: ['opt_eu'] }] } }),
      controllerModule, undefined, { wait: false },
    )
    await settle()
    run.ai.send('RUN_FINISHED', finalAnswer('v2 changed the export.'))
    run.ai.finish()
    await run.res.ended
    await run.done
    await settle()
    const body = run.ai.streamCalls[0]?.body as Record<string, unknown>
    expect(body).to.not.have.property('openCardReply')
    expect(body).to.not.have.property('answers')
  })

  describe('a turn that went through a question card', () => {
    const rowsOf = (run: Awaited<ReturnType<typeof startStream>>) =>
      run.messages().map((m) => `${String(m.messageType)}: ${String(m.content)}`)

    async function finish(run: Awaited<ReturnType<typeof startStream>>, answer: string) {
      run.ai.send('RUN_FINISHED', finalAnswer(answer))
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()
    }

    it('asks the edited question again from the start, without the old card turn in its history', async () => {
      const run = await startStream(editFlow({ edit: 'What changed in v2?', turn: 'card', earlierTurn: true }), controllerModule, undefined, { wait: false })
      await settle()

      const body = run.ai.streamCalls[0]?.body as { query: string; previousConversations: unknown[] }
      expect(body.query).to.equal('What changed in v2?')
      const history = JSON.stringify(body.previousConversations)
      expect(history).to.contain('An earlier question')
      expect(history).to.not.contain('Which one do you enjoy?')
      expect(history).to.not.contain('User selections')
    })

    it('replaces the whole card turn with the new answer', async () => {
      const run = await startStream(editFlow({ edit: 'What changed in v2?', turn: 'card' }), controllerModule, undefined, { wait: false })
      await settle()

      await finish(run, 'Two things.')

      expect(rowsOf(run)).to.deep.equal(['user_query: What changed in v2?', 'bot_response: Two things.'])
      expect(run.conversation().title).to.equal('What changed in v2?')
      expect(writtenTitles()).to.deep.equal(['What changed in v2?'])
      const retired = run.store.messagesOf(run.conversation()._id).filter(isRetired)
      expect(retired.map((m) => m.messageType), 'the card, its answers and the old reply are kept as retired rows')
        .to.have.members(['bot_response', 'tool_call', 'user_query'])
      for (const row of retired) expect(row.content, 'a retired row is emptied').to.equal('')
    })

    it('leaves earlier turns alone', async () => {
      const run = await startStream(editFlow({ edit: 'What changed in v2?', turn: 'card', earlierTurn: true }), controllerModule, undefined, { wait: false })
      await settle()

      await finish(run, 'Two things.')

      expect(rowsOf(run)).to.deep.equal([
        'user_query: An earlier question',
        'bot_response: An earlier answer.',
        'user_query: What changed in v2?',
        'bot_response: Two things.',
      ])
      expect(run.conversation().title).to.equal(FIRST_QUESTION)
    })

    it('keeps the whole turn when the run fails', async () => {
      const run = await startStream(editFlow({ edit: 'What changed in v2?', turn: 'card' }), controllerModule, undefined, { wait: false })
      const before = rowsOf(run)
      await settle()

      run.ai.send('RUN_ERROR', { runId: RUN, message: 'The AI model is not responding right now.', code: 'stream_error' })
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()

      expect(rowsOf(run).slice(0, 4)).to.deep.equal(before.slice(0, 4))
      expect(run.messages().filter((m) => m.messageType === 'user_query').map((m) => m.content))
        .to.deep.equal([FIRST_QUESTION, CARD_ANSWERS])
    })

    it('asks the turn again from its first question when the text was not edited', async () => {
      const run = await startStream(editFlow({ edit: FIRST_QUESTION, turn: 'card' }), controllerModule, undefined, { wait: false })
      await settle()

      await finish(run, 'Pop and an adventure.')

      expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(FIRST_QUESTION)
      expect(rowsOf(run)).to.deep.equal([`user_query: ${FIRST_QUESTION}`, 'bot_response: Pop and an adventure.'])
    })

    describe('a regenerate with no edit', () => {
      it('asks the first question again, without the old card turn in its history', async () => {
        const run = await startStream(editFlow({ turn: 'card', earlierTurn: true }), controllerModule, undefined, { wait: false })
        await settle()

        const body = run.ai.streamCalls[0]?.body as { query: string; previousConversations: unknown[] }
        expect(body.query).to.equal(FIRST_QUESTION)
        const history = JSON.stringify(body.previousConversations)
        expect(history).to.contain('An earlier question')
        expect(history).to.not.contain('Which one do you enjoy?')
        expect(history).to.not.contain('User selections')
      })

      it('replaces the old card, its answers and the old reply with the new answer', async () => {
        const run = await startStream(editFlow({ turn: 'card', earlierTurn: true }), controllerModule, undefined, { wait: false })
        await settle()

        await finish(run, 'Pop and an adventure.')

        expect(rowsOf(run)).to.deep.equal([
          'user_query: An earlier question',
          'bot_response: An earlier answer.',
          `user_query: ${FIRST_QUESTION}`,
          'bot_response: Pop and an adventure.',
        ])
        expect(run.answer()?.content).to.equal('Pop and an adventure.')
        expect(run.conversation().title).to.equal(FIRST_QUESTION)
      })

      it('leaves only the new card when the run asks again', async () => {
        const run = await startStream(editFlow({ turn: 'card' }), controllerModule, undefined, { wait: false })
        await settle()

        run.ai.send('CUSTOM', { name: 'ask_user_question', value: { toolData: { question: 'Which quarter?' } } })
        run.ai.send('RUN_FINISHED', { runId: RUN, result: { answer: '', citations: [], status: 'waiting_input' } })
        run.ai.finish()
        await run.res.ended
        await run.done
        await settle()

        expect(run.messages().filter((m) => m.messageType === 'user_query').map((m) => m.content))
          .to.deep.equal([FIRST_QUESTION])
        // A regenerated answer carries its card itself; the old card's row is retired.
        expect(run.messages().filter((m) => m.messageType === 'tool_call')).to.deep.equal([])
        expect(JSON.stringify(run.answer()?.tools)).to.contain('Which quarter?')
      })

      it('keeps the whole turn when the run fails', async () => {
        const run = await startStream(editFlow({ turn: 'card' }), controllerModule, undefined, { wait: false })
        const before = rowsOf(run)
        await settle()

        run.ai.send('RUN_ERROR', { runId: RUN, message: 'The AI model is not responding right now.', code: 'stream_error' })
        run.ai.finish()
        await run.res.ended
        await run.done
        await settle()

        expect(rowsOf(run).slice(0, 4)).to.deep.equal(before.slice(0, 4))
        expect(run.messages().filter((m) => m.messageType === 'user_query').map((m) => m.content))
          .to.deep.equal([FIRST_QUESTION, CARD_ANSWERS])
      })

      it('keeps the card rows when the new answer cannot be saved', async () => {
        sinon.stub(searchUtils, 'handleRegenerationSuccess').rejects(new Error('database is down'))
        const run = await startStream(editFlow({ turn: 'card' }), controllerModule, undefined, { wait: false })
        const before = rowsOf(run)
        await settle()

        await finish(run, 'Pop and an adventure.')

        const after = rowsOf(run)
        for (const row of before.slice(1, 4)) expect(after, `${row} is still there`).to.include(row)
      })

      it('asks the first question again when the card answers were sent twice', async () => {
        const run = await startStream(editFlow({ turn: 'card', answersSentTwice: true, earlierTurn: true }), controllerModule, undefined, { wait: false })
        await settle()

        expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(FIRST_QUESTION)
        await finish(run, 'Pop and an adventure.')

        expect(rowsOf(run)).to.deep.equal([
          'user_query: An earlier question',
          'bot_response: An earlier answer.',
          `user_query: ${FIRST_QUESTION}`,
          'bot_response: Pop and an adventure.',
        ])
      })

      it('still finds a second send whose typed answer has a quote and an arrow in it', async () => {
        const quotedAnswer = 'User selections:\n1. "What do you enjoy?" → Say "yes" → continue'
        const run = await startStream(editFlow({ turn: 'card', answersSentTwice: quotedAnswer }), controllerModule, undefined, { wait: false })
        await settle()

        expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(FIRST_QUESTION)
      })

      // Typed after a card turn, these quote the card's question but are not a second send of its answers.
      for (const [why, typed] of [
        ['it also quotes a question the card never asked', 'User selections:\n1. "What do you enjoy?" → Pop\n2. "And what next?" → Jazz'],
        ['it is not written the way the app writes answers', 'User selections: is "What do you enjoy?" → Pop the right pick?'],
        ['it asks something on a line of its own', 'User selections:\n1. "What do you enjoy?" → Pop\nWhy was this recommended?'],
      ] as const) {
        it(`keeps a typed question and the card turn when ${why}`, async () => {
          const run = await startStream(editFlow({ turn: 'card', answersSentTwice: typed }), controllerModule, undefined, { wait: false })
          await settle()

          expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(typed)
          await finish(run, 'Pop and an adventure.')

          expect(run.messages().filter((m) => m.messageType === 'user_query').map((m) => m.content))
            .to.deep.equal([FIRST_QUESTION, CARD_ANSWERS, typed])
          expect(run.messages().filter((m) => m.messageType === 'tool_call')).to.have.length(1)
        })
      }

      it('only redoes the reply when the turn also answered an approval card', async () => {
        const run = await startStream(editFlow({ turn: 'card-after-approval' }), controllerModule, undefined, { wait: false })
        await settle()

        await finish(run, 'Pop and an adventure.')

        expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(CARD_ANSWERS)
        expect(run.messages().filter((m) => m.messageType === 'user_query').map((m) => m.content))
          .to.deep.equal([FIRST_QUESTION, 'Tool approval: allow once', CARD_ANSWERS])
      })
    })

    for (const edit of [undefined, 'What changed in v2?']) {
      it(`keeps the turn when a message was added before its card, ${edit ? 'edited' : 'not edited'}`, async () => {
        const run = await startStream(editFlow({ edit, turn: 'card', addedBeforeCard: 'And the older ones?' }), controllerModule, undefined, { wait: false })
        await run.done
        await settle()

        expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.match(/You added messages while this answer was being written/)
        expect(run.ai.streamCalls).to.deep.equal([])
        expect(rowsOf(run)).to.deep.equal([
          `user_query: ${FIRST_QUESTION}`,
          'bot_response: Which one do you enjoy?',
          'tool_call: ',
          `user_query: ${CARD_ANSWERS}`,
          'bot_response: An older answer.',
        ])
        expect(run.messages()[1]?.parts).to.deep.equal([{ type: 'user_input', content: 'And the older ones?', messageSeq: 1 }])
      })
    }

    it('refuses an edit when the turn also answered an approval card', async () => {
      const run = await startStream(editFlow({ edit: 'What changed in v2?', turn: 'card-after-approval' }), controllerModule, undefined, { wait: false })
      await run.done
      await settle()

      expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.match(/cannot be edited/)
      expect(run.ai.streamCalls).to.deep.equal([])
    })

    it('refuses an edit when the question the card answers is not there', async () => {
      const run = await startStream(editFlow({ edit: 'What changed in v2?', turn: 'card-without-question' }), controllerModule, undefined, { wait: false })
      await run.done
      await settle()

      expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.match(/cannot be edited/)
      expect(run.ai.streamCalls).to.deep.equal([])
    })
  })

  it('refuses an edit that imitates the answers to a question card', async () => {
    const run = await startStream(editFlow({ edit: 'User selections:\n1. "x" → y' }), controllerModule, undefined, { wait: false })
    await run.done
    await settle()

    expect(run.ai.streamCalls).to.deep.equal([])
    expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
  })

  for (const imitation of ['  Tool approval: allow once', '\n User selections:\n1. "x" → y']) {
    it(`refuses an edit that imitates an app message even with leading whitespace (${JSON.stringify(imitation.slice(0, 12))})`, async () => {
      const run = await startStream(editFlow({ edit: imitation }), controllerModule, undefined, { wait: false })
      await run.done
      await settle()

      expect(run.ai.streamCalls).to.deep.equal([])
      expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
    })
  }

  describe('editing the files of the question', () => {
    async function finish(run: Awaited<ReturnType<typeof startStream>>, answer = 'Two things.') {
      run.ai.send('RUN_FINISHED', finalAnswer(answer))
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()
    }
    const start = async (options: Parameters<typeof editFlow>[0]) => {
      const run = await startStream(editFlow(options), controllerModule, undefined, { wait: false })
      await settle()
      return run
    }

    it('keeps the files stored with the question when the edit sends none', async () => {
      const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A] })

      expect(sentFiles(run)).to.deep.equal(['rec-a'])
      await finish(run)

      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
    })

    it('replaces the files with the ones the edit sends, for the AI service and in the stored question', async () => {
      const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_B] })

      expect(sentFiles(run)).to.deep.equal(['rec-b'])
      await finish(run)

      expect(lastQuestionFiles(run)).to.deep.equal(['rec-b'])
      expect(lastQuestion(run)).to.equal('What changed in v2?')
      expect(lastQuestionPutBy(run), 'the editor put it there').to.deep.equal([{ recordId: 'rec-b', userId: String(OWNER) }])
      expect(run.res.body, 'and the page is not told').to.not.include('filesPutBy')
    })

    it('adds a file next to the stored ones', async () => {
      const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_A, FILE_B] })
      await finish(run)

      expect(sentFiles(run)).to.deep.equal(['rec-a', 'rec-b'])
      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a', 'rec-b'])
    })

    it('stores a file named twice once', async () => {
      const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_A, FILE_B, FILE_B, FILE_A] })

      expect(sentFiles(run)).to.deep.equal(['rec-a', 'rec-b'])
      await finish(run)

      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a', 'rec-b'])
    })

    it('does not count a repeated file as a change of files', async () => {
      const run = await start({ edit: FIRST_QUESTION, storedFiles: [FILE_A], files: [FILE_A, FILE_A] })
      await finish(run)

      expect(sentFiles(run)).to.deep.equal(['rec-a'])
      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
    })

    it('removes every file when the edit sends an empty list', async () => {
      const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], files: [] })

      expect(sentFiles(run)).to.deep.equal([])
      await finish(run)

      expect(lastQuestionFiles(run)).to.deep.equal([])
    })

    it('counts a change of files alone as an edit, and asks the stored question', async () => {
      const run = await start({ storedFiles: [FILE_A], files: [FILE_B] })

      expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(FIRST_QUESTION)
      await finish(run)

      expect(lastQuestionFiles(run)).to.deep.equal(['rec-b'])
      expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
      expect(run.answer()?.content).to.equal('Two things.')
    })

    it('treats the same files and the same text as a plain regenerate', async () => {
      const run = await start({ edit: FIRST_QUESTION, storedFiles: [FILE_A, FILE_B], files: [FILE_B, FILE_A] })
      await finish(run)

      expect(sentFiles(run)).to.deep.equal(['rec-a', 'rec-b'])
      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a', 'rec-b'])
    })

    it('keeps the stored files when the run fails', async () => {
      const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_B] })

      run.ai.send('RUN_ERROR', { runId: RUN, message: 'The AI model is not responding right now.', code: 'stream_error' })
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()

      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
      expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
    })

    it('stores the new files with the partial answer when the user leaves mid-answer', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      const run = await start({ failed: true, edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_B] })

      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Two '))
      await settle()
      run.res.disconnect()
      await settle(10)
      asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
      await settle(20)

      expect(lastQuestionFiles(run)).to.deep.equal(['rec-b'])
    })

    it('asks a card turn with the files of its first question, not of the card answers', async () => {
      const run = await start({ edit: 'What changed in v2?', turn: 'card', storedFiles: [FILE_A] })

      expect(sentFiles(run)).to.deep.equal(['rec-a'])
      await finish(run)

      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
    })

    it('replaces the files of a card turn at its first question', async () => {
      const run = await start({ edit: 'What changed in v2?', turn: 'card', storedFiles: [FILE_A], files: [FILE_B] })
      await finish(run)

      expect(sentFiles(run)).to.deep.equal(['rec-b'])
      expect(run.messages().map((m) => `${String(m.messageType)}: ${String(m.content)}`))
        .to.deep.equal(['user_query: What changed in v2?', 'bot_response: Two things.'])
      expect(lastQuestionFiles(run)).to.deep.equal(['rec-b'])
    })

    it('refuses a change of files on a card turn whose question is not there', async () => {
      const run = await start({ turn: 'card-without-question', files: [FILE_B] })
      await run.done
      await settle()

      expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.match(/cannot be edited/)
      expect(run.ai.streamCalls).to.deep.equal([])
    })

    it('asks a card turn again with its stored files when the files sent are the stored ones', async () => {
      const run = await start({ turn: 'card', storedFiles: [FILE_A], files: [FILE_A] })
      await finish(run)

      expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(FIRST_QUESTION)
      expect(sentFiles(run)).to.deep.equal(['rec-a'])
      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
    })
  })

  describe('which turns count as card turns, and what an edit takes with it', () => {
    const TYPED = 'User selections: what does this mean?'
    const rowsOf = (run: Awaited<ReturnType<typeof startStream>>) =>
      run.messages().map((m) => `${String(m.messageType)}: ${String(m.content)}`)
    const start = async (options: Parameters<typeof editFlow>[0]) => {
      const run = await startStream(editFlow(options), controllerModule, undefined, { wait: false })
      await settle()
      return run
    }
    async function finish(run: Awaited<ReturnType<typeof startStream>>, answer = 'Two things.') {
      run.ai.send('RUN_FINISHED', finalAnswer(answer))
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()
    }

    it('treats a card stamped on the reply, with no row of its own, as a card turn', async () => {
      const run = await start({ edit: 'What changed in v2?', turn: 'card-on-reply' })
      await finish(run)

      expect(rowsOf(run)).to.deep.equal(['user_query: What changed in v2?', 'bot_response: Two things.'])
    })

    it('edits only the question the reader typed when it merely starts like card answers', async () => {
      const run = await start({ edit: 'What changed in v2?', question: TYPED, earlierTurn: true })

      const body = run.ai.streamCalls[0]?.body as { query: string; previousConversations: unknown[] }
      expect(body.query).to.equal('What changed in v2?')
      expect(JSON.stringify(body.previousConversations)).to.contain('An earlier question')
      await finish(run)

      expect(rowsOf(run)).to.deep.equal([
        'user_query: An earlier question',
        'bot_response: An earlier answer.',
        'user_query: What changed in v2?',
        'bot_response: Two things.',
      ])
    })

    it('regenerates a question that starts like card answers as it was', async () => {
      const run = await start({ question: TYPED, earlierTurn: true })
      await finish(run)

      expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(TYPED)
      expect(rowsOf(run).slice(0, 2)).to.deep.equal(['user_query: An earlier question', 'bot_response: An earlier answer.'])
    })

    it('keeps the card rows when the new answer cannot be saved', async () => {
      sinon.stub(searchUtils, 'handleRegenerationSuccess').rejects(new Error('database is down'))
      const run = await start({ edit: 'What changed in v2?', turn: 'card' })
      const before = rowsOf(run)

      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()

      const after = rowsOf(run)
      for (const row of before.slice(1, 4)) expect(after, `${row} is still there`).to.include(row)
      expect(after.filter((row) => row.startsWith('tool_call'))).to.have.length(1)
    })

    it('drops the card rows after the partial answer when the user leaves mid-answer', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      const run = await start({ failed: true, edit: 'What changed in v2?', turn: 'card' })

      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Two '))
      await settle()
      run.res.disconnect()
      await settle(10)
      asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
      await settle(20)

      expect(rowsOf(run)).to.deep.equal(['user_query: What changed in v2?', 'bot_response: Two '])
    })

    it('keeps the card rows when the user leaves mid-answer and the edited question cannot be saved', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      sinon.stub(searchUtils, 'updateUserQueryContent').resolves(null as never)
      const run = await start({ edit: 'What changed in v2?', turn: 'card' })
      const before = rowsOf(run)

      run.ai.send('TEXT_MESSAGE_CONTENT', delta('Two '))
      await settle()
      run.res.disconnect()
      await settle(10)
      asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
      await settle(20)

      const after = rowsOf(run)
      for (const row of before.slice(0, 4)) expect(after, `${row} is still there`).to.include(row)
      expect(after.filter((row) => row.startsWith('tool_call'))).to.have.length(1)
      // The answer was one to the edited question, and may use a file sent with it.
      expect(after.join('\n')).to.not.contain('Two ')
    })

    it('keeps the whole card turn when the user leaves before any answer text', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      const run = await start({ edit: 'What changed in v2?', turn: 'card' })
      const before = rowsOf(run)

      run.res.disconnect()
      await settle(10)
      asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
      await settle(20)

      expect(rowsOf(run).slice(0, 4)).to.deep.equal(before.slice(0, 4))
    })
  })

  describe('an edit that is refused', () => {
    const CARD_ANSWERS_TEXT = 'User selections:\n1. "x" → y'
    const start = async (options: Parameters<typeof editFlow>[0]) => {
      const run = await startStream(editFlow(options), controllerModule, undefined, { wait: false })
      await run.done
      await settle()
      return run
    }

    /** The stored answer is the one the chat had: not replaced by the error the refusal shows. */
    const expectAnswerKept = (run: Awaited<ReturnType<typeof startStream>>) => {
      expect(run.res.eventsOf('RUN_ERROR')).to.have.length(1)
      expect(run.ai.streamCalls).to.deep.equal([])
      const answer = run.answer()
      expect(answer?.messageType).to.equal('bot_response')
      expect(answer?.content).to.equal('An older answer.')
      expect(run.messages().some((m) => m.messageType === 'error')).to.equal(false)
    }

    it('keeps the answer when the text imitates a tool approval', async () => {
      expectAnswerKept(await start({ edit: 'Tool approval: allow once' }))
    })

    it('keeps the answer when the text imitates the answers to a question card', async () => {
      expectAnswerKept(await start({ edit: CARD_ANSWERS_TEXT }))
    })

    it('keeps the answer of a card turn that also answered an approval card', async () => {
      expectAnswerKept(await start({ edit: 'What changed in v2?', turn: 'card-after-approval' }))
    })

    it('keeps the answer of a card turn whose question is not there', async () => {
      expectAnswerKept(await start({ edit: 'What changed in v2?', turn: 'card-without-question' }))
    })

    it('keeps the answer when only the files of such a turn were changed', async () => {
      expectAnswerKept(await start({ turn: 'card-without-question', files: [FILE_B] }))
    })
  })

  describe('a run that fails, a save that fails, and questions that are not the last', () => {
    const TYPED = 'User selections: what does this mean?'
    const FAILURE = {
      answer: 'The model is rate limited right now.',
      citations: [],
      confidence: 'Low',
      answerMatchType: 'Error',
      errorCode: 'rate_limit',
    }
    type Run = Awaited<ReturnType<typeof startStream>>
    const rowsOf = (run: Run) => run.messages().map((m) => `${String(m.messageType)}: ${String(m.content)}`)
    const start = async (options: Parameters<typeof editFlow>[0]) => {
      const run = await startStream(editFlow(options), controllerModule, undefined, { wait: false })
      await settle()
      return run
    }
    async function end(run: Run) {
      run.ai.finish()
      await run.res.ended
      await run.done
      await settle()
    }

    it('keeps the question, its files and its title when the run ends in an error answer', async () => {
      const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_B] })

      run.ai.send('RUN_FINISHED', { runId: RUN, result: FAILURE })
      await end(run)

      expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
      expect(run.conversation().title).to.equal(FIRST_QUESTION)
      expect(writtenTitles()).to.deep.equal([])
      expect(run.answer()?.content, 'its answer too').to.equal('An older answer.')
    })

    it('keeps the whole card turn when the run ends in an error answer', async () => {
      const run = await start({ edit: 'What changed in v2?', turn: 'card' })
      const before = rowsOf(run)

      run.ai.send('RUN_FINISHED', { runId: RUN, result: FAILURE })
      await end(run)

      expect(rowsOf(run).slice(0, 4)).to.deep.equal(before.slice(0, 4))
      expect(run.messages().filter((m) => m.messageType === 'user_query').map((m) => m.content))
        .to.deep.equal([FIRST_QUESTION, CARD_ANSWERS])
    })

    it('keeps the question when the run ends with no answer at all', async () => {
      const run = await start({ edit: 'What changed in v2?', turn: 'card' })

      run.ai.send('RUN_FINISHED', finalAnswer('   '))
      await end(run)

      expect(run.messages().filter((m) => m.messageType === 'user_query').map((m) => m.content))
        .to.deep.equal([FIRST_QUESTION, CARD_ANSWERS])
    })

    it('saves the edit when the new answer is a question card of its own', async () => {
      const run = await start({ edit: 'What changed in v2?', turn: 'card' })

      run.ai.send('CUSTOM', { name: 'ask_user_question', value: { toolData: { question: 'Which quarter?' } } })
      // A reply that only asks a question has no text; the run reports it is waiting for the answer.
      run.ai.send('RUN_FINISHED', { runId: RUN, result: { answer: '', citations: [], status: 'waiting_input' } })
      await end(run)

      expect(lastQuestion(run)).to.equal('What changed in v2?')
      expect(run.messages().filter((m) => m.messageType === 'user_query')).to.have.length(1)
    })

    it('saves the edit when the reader stopped the run after some answer text', async () => {
      const run = await start({ edit: 'What changed in v2?' })

      run.ai.send('RUN_FINISHED', { runId: RUN, result: { answer: 'Two ', citations: [], status: 'stopped' } })
      await end(run)

      expect(lastQuestion(run)).to.equal('What changed in v2?')
      expect(run.answer()?.content).to.equal('Two ')
    })

    it('leaves the question, files and title as they were when the new answer cannot be saved', async () => {
      sinon.stub(searchUtils, 'handleRegenerationSuccess').rejects(new Error('database is down'))
      const storedPutBy = [{ recordId: 'rec-a', userId: 'someone-else' }]
      const WRITER = 'ca71ca71ca71ca71ca71ca71'
      const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_B], storedPutBy, questionFields: { metadata: { partAuthorId: WRITER } } })

      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      await end(run)

      expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
      // The edit is stored with its answer, or not at all: the question still names its writer, not who edited it.
      expect(lastQuestionSaidBy(run)).to.equal(WRITER)
      expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
      expect(lastQuestionPutBy(run), 'as they had been put').to.deep.equal(storedPutBy)
      expect(run.conversation().title).to.equal(FIRST_QUESTION)
      // The error saved after it must not carry the edited title either.
      expect(writtenTitles()).to.deep.equal([])
    })

    for (const [whose, questionFields, expected] of [
      ["another member's", { metadata: { partAuthorId: '65f000000000000000000abc' } }, '65f000000000000000000abc'],
      ['nobody known, as in an older copy', { copied: true }, undefined],
    ] as const) {
      it(`puts the question back as the words of who said it: ${whose}`, async () => {
        sinon.stub(searchUtils, 'handleRegenerationSuccess').rejects(new Error('database is down'))
        const run = await start({ edit: 'What changed in v2?', questionFields })

        run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
        await end(run)

        expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
        expect(lastQuestionSaidBy(run)).to.equal(expected)
      })
    }

    describe('in a chat that was handed over', () => {
      const BOB = 'b0b0b0b0b0b0b0b0b0b0b0b0'
      const lastRow = (run: Awaited<ReturnType<typeof startStream>>, type: string) => {
        const row = run.messages().filter((m) => m.messageType === type).at(-1)
        const id = (v: unknown): string | null => (v == null ? null : (v as { toString(): string }).toString())
        return { content: row?.content, author: id(row?.authorUserId), asker: id(row?.requestedBy) }
      }

      /** The earlier owner's files that whoever asks now can open. */
      const canOpen = (...files: Array<typeof FILE_A>) => {
        const real = askedAgain.questionAskedAgain
        sinon.stub(askedAgain, 'questionAskedAgain').callsFake(async (...args) => {
          const asked = await real(...args)
          return asked && { ...asked, attachments: files }
        })
      }

      it("stores the new words as those of whoever wrote them, and the earlier owner's file as theirs", async () => {
        canOpen(FILE_A)
        const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], handedOverFrom: BOB })
        run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
        await end(run)

        expect(lastRow(run, 'user_query')).to.deep.equal({ content: 'What changed in v2?', author: String(OWNER), asker: null })
        expect(lastQuestionPutBy(run)).to.deep.equal([{ recordId: 'rec-a', userId: BOB, assumed: true }])
        expect(lastRow(run, 'bot_response')).to.deep.equal({ content: 'Two things.', author: null, asker: String(OWNER) })
      })

      for (const saved of [true, false]) {
        it(`${saved ? 'stores' : 'puts back'} the files of a question it takes over${saved ? ' as it is asked: without one its editor cannot open' : ', the closed one too, when the new answer cannot be saved'}`, async () => {
          canOpen(FILE_B)
          if (!saved) sinon.stub(searchUtils, 'handleRegenerationSuccess').rejects(new Error('database is down'))
          const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A, FILE_B], handedOverFrom: BOB })
          expect(sentFiles(run)).to.deep.equal(['rec-b'])
          run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
          await end(run)

          expect(lastQuestionFiles(run)).to.deep.equal(saved ? ['rec-b'] : ['rec-a', 'rec-b'])
          if (saved) expect(lastQuestionPutBy(run)).to.deep.equal([{ recordId: 'rec-b', userId: BOB, assumed: true }])
        })
      }

      it('leaves a question asked again without new words as it was, and gives the answer to whoever asked', async () => {
        const run = await start({ handedOverFrom: BOB })
        run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
        await end(run)

        expect(lastRow(run, 'user_query')).to.deep.equal({ content: FIRST_QUESTION, author: null, asker: null })
        expect(lastRow(run, 'bot_response').asker).to.equal(String(OWNER))
      })

      for (const [how, type, payload] of [
        ['fails part way', 'RUN_ERROR', { runId: RUN, message: 'The AI model is not responding right now.', code: 'stream_error' }],
        ['ends in an error answer', 'RUN_FINISHED', { runId: RUN, result: FAILURE }],
      ] as const)
        for (const edit of [undefined, 'What changed in v2?'])
          it(`leaves the answer, whose the question is and its files when ${edit ? 'an edit' : 'a regenerate'} of the next owner's ${how}`, async () => {
            canOpen(FILE_B)
            const storedPutBy = [{ recordId: 'rec-a', userId: BOB }]
            const run = await start({ edit, storedFiles: [FILE_A], ...(edit && { files: [FILE_B] }), storedPutBy, handedOverFrom: BOB })
            run.ai.send(type, payload)
            await end(run)

            expect(lastRow(run, 'user_query')).to.deep.equal({ content: FIRST_QUESTION, author: null, asker: null })
            expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
            expect(lastQuestionPutBy(run)).to.deep.equal(storedPutBy)
            expect(lastRow(run, 'bot_response')).to.deep.equal({ content: 'An older answer.', author: null, asker: null })
            expect(run.messages().filter((m) => m.messageType === 'error')).to.deep.equal([])
            expect(String(run.conversation().failedRunBy)).to.equal(String(OWNER))
          })

      it('leaves a question its writer\'s when the new answer cannot be saved', async () => {
        sinon.stub(searchUtils, 'handleRegenerationSuccess').rejects(new Error('database is down'))
        const CARL = 'ca71ca71ca71ca71ca71ca71'
        const storedPutBy = [{ recordId: 'rec-a', userId: BOB }]
        const run = await start({ edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_B], storedPutBy, handedOverFrom: BOB, questionFields: { metadata: { partAuthorId: CARL } } })
        run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
        await end(run)

        expect(lastRow(run, 'user_query')).to.deep.equal({ content: FIRST_QUESTION, author: null, asker: null })
        expect(lastQuestionSaidBy(run)).to.equal(CARL)
        expect(lastQuestionFiles(run)).to.deep.equal(['rec-a'])
        expect(lastQuestionPutBy(run)).to.deep.equal(storedPutBy)
        expect(run.conversation().title).to.equal(FIRST_QUESTION)
      })
    })

    const CHANGED = CARD_ANSWERS.replace('Pop', 'Jazz')
    for (const [what, options] of [
      ['an edited question', { edit: 'What changed in v2?', storedFiles: [FILE_A], files: [FILE_B] }],
      ['an edited card turn', { edit: 'What changed in v2?', turn: 'card' }],
      ["a card's changed answers", { turn: 'card', answers: CHANGED }],
    ] as Array<[string, Parameters<typeof editFlow>[0]]>) {
      it(`writes ${what} with the new answer`, async () => {
        const run = await start(options)
        run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
        await end(run)
        expect(rowsOf(run).slice(-2)).to.deep.equal([`user_query: ${options.answers ?? options.edit}`, 'bot_response: Two things.'])
      })

      it(`leaves the turn of ${what} as it was when the store refuses the new answer`, async () => {
        const run = await start(options)
        const [rows, files] = [rowsOf(run), lastQuestionFiles(run)]
        const repo = getConversationRepository()
        const replace = repo.replaceMessage.bind(repo)
        const refused = sinon.stub(repo, 'replaceMessage').callsFake((id, org, row, ...rest) =>
          row.content === 'Two things.' ? Promise.reject(new Error('database is down')) : replace(id, org, row, ...rest),
        )
        run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
        await end(run)
        expect(refused.called).to.equal(true)
        expect(rowsOf(run)).to.deep.equal(rows)
        expect(lastQuestionFiles(run)).to.deep.equal(files)
        expect(run.conversation().title).to.equal(FIRST_QUESTION)
        expect(run.conversation().status).to.equal('Failed')
        expect(run.res.eventsOf('RUN_ERROR')).to.have.length(1)
      })

      it(`writes nothing of ${what} nor a partial answer once another run took the chat`, async () => {
        const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
        const run = await start({ ...options, failed: true })
        run.ai.send('TEXT_MESSAGE_CONTENT', delta('Two '))
        await settle()
        await ChatSession.updateOne({ _id: run.conversation()._id, orgId: ORG }, { $set: { activeRunId: 'run-2' } })
        const [rows, status] = [rowsOf(run), run.conversation().status]
        run.res.disconnect()
        await settle(10)
        asOwnerRequest(() => clock.tick(DETACHED_RUN_MAX_MS + 1))
        await settle(20)
        expect(rowsOf(run)).to.deep.equal(rows)
        expect(run.conversation().status).to.equal(status)
        expect(run.conversation().title).to.equal(FIRST_QUESTION)
      })

      for (const [how, finish] of [
        ['its answer', (run: Run) => run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))],
        ['its failure', (run: Run) => run.ai.send('RUN_ERROR', { runId: RUN, message: 'The model is down.', code: 'stream_error' })],
        ['a broken stream', (run: Run) => run.ai.breakConnection(new TypeError('terminated'))],
      ] as const)
        it(`writes nothing of ${what} nor ${how} once another run took the chat, and says so`, async () => {
          const run = await start(options)
          await ChatSession.updateOne({ _id: run.conversation()._id, orgId: ORG }, { $set: { activeRunId: 'run-2' } })
          const [rows, files, status] = [rowsOf(run), lastQuestionFiles(run), run.conversation().status]
          finish(run)
          if (how !== 'a broken stream') run.ai.finish()
          await run.res.ended
          await run.done
          await settle()
          expect(rowsOf(run)).to.deep.equal(rows)
          expect(lastQuestionFiles(run)).to.deep.equal(files)
          expect(run.conversation().status, 'the chat is as the other run has it').to.equal(status)
          expect(run.conversation().title).to.equal(FIRST_QUESTION)
          expect(run.res.eventsOf('RUN_ERROR').at(-1)?.data.message).to.be.a('string')
          if (how === 'its answer') expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.equal('This answer was stopped. Ask again.')
        })
    }

    it('asks nothing when the chat got another owner, or was deleted, since the request was let in', async () => {
      sinon.stub(searchUtils, 'reserveRun').resolves(null)
      const run = await start({ edit: 'What changed in v2?' })
      await end(run)
      expect(run.ai.streamCalls).to.have.length(0)
      expect(rowsOf(run)).to.deep.equal([`user_query: ${FIRST_QUESTION}`, 'bot_response: An older answer.'])
      expect(run.res.eventsOf('RUN_ERROR')).to.have.length(1)
    })

    for (const turn of ['plain', 'card'] as const)
      it(`keeps the edited question with its answer when the saved answer of a ${turn} turn cannot be shown`, async () => {
        const view = sinon.stub(searchUtils, 'conversationForViewer').rejects(new Error('the view failed'))
        const run = await start({ edit: 'What changed in v2?', ...(turn === 'card' && { turn }) })
        run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
        await end(run)

        expect(view.called).to.equal(true)
        expect(rowsOf(run)).to.deep.equal(['user_query: What changed in v2?', 'bot_response: Two things.'])
        expect(run.conversation().title).to.equal('What changed in v2?')
        expect(run.conversation().status).to.not.equal('Failed')
        const [error] = run.res.eventsOf('RUN_ERROR')
        expect(error?.data.message).to.match(/^The answer was saved/)
        expect(error?.data.code).to.equal('answer_saved')
        expect(error?.data, 'the frame has no conversation').to.not.have.property('conversation')
      })

    it('saves no question for a run that no longer holds the chat', async () => {
      const write = sinon.spy(searchUtils, 'updateUserQueryContent')
      sinon.stub(turnRun, 'turnWrite').rejects(new LeaseLostError('run-1'))
      const run = await start({ edit: 'What changed in v2?' })
      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      await end(run)

      expect(write.called).to.equal(false)
      expect(lastQuestion(run)).to.equal(FIRST_QUESTION)
      expect(run.answer()?.content).to.equal('An older answer.')
    })

    it('puts the question back and keeps the card rows when the new answer of a card turn cannot be saved', async () => {
      sinon.stub(searchUtils, 'handleRegenerationSuccess').rejects(new Error('database is down'))
      const run = await start({ edit: 'What changed in v2?', turn: 'card' })
      const before = rowsOf(run)

      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      await end(run)

      expect(rowsOf(run).slice(0, 4)).to.deep.equal(before.slice(0, 4))
    })

    it('refuses an edit of an older question while a newer one has no answer', async () => {
      const run = await startStream(
        editFlow({ edit: 'What changed in v2?', unansweredQuestion: 'And what about v3?' }),
        controllerModule, undefined, { wait: false },
      )
      await run.done
      await settle()

      expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.match(/last question/)
      expect(run.ai.streamCalls).to.deep.equal([])
      expect(run.answer()?.content).to.equal('An older answer.')
      expect(run.messages().filter((m) => m.messageType === 'user_query').map((m) => m.content))
        .to.deep.equal([FIRST_QUESTION, 'And what about v3?'])
    })

    it('edits only a typed question that follows a card turn, and leaves that turn alone', async () => {
      const run = await start({ edit: 'What changed in v2?', question: TYPED, cardTurnBefore: true })

      expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal('What changed in v2?')
      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      await end(run)

      expect(rowsOf(run)).to.deep.equal([
        'user_query: An earlier card question',
        'bot_response: Which one do you enjoy?',
        'tool_call: ',
        `user_query: ${CARD_ANSWERS}`,
        'bot_response: An earlier answer.',
        'user_query: What changed in v2?',
        'bot_response: Two things.',
      ])
    })

    it('treats a typed question written like card answers, after a card turn, as a question of its own', async () => {
      const lookalike = 'User selections:\n1. "What should I read next?" → anything'
      const run = await start({ question: lookalike, cardTurnBefore: true })

      expect((run.ai.streamCalls[0]?.body as { query: string }).query).to.equal(lookalike)
      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      await end(run)

      expect(rowsOf(run)).to.have.length(7)
      expect(rowsOf(run).slice(-2)).to.deep.equal([`user_query: ${lookalike}`, 'bot_response: Two things.'])
    })

    it('edits a first question that starts like card answers as an ordinary question', async () => {
      const run = await start({ edit: 'What changed in v2?', question: TYPED })

      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      await end(run)

      expect(rowsOf(run)).to.deep.equal(['user_query: What changed in v2?', 'bot_response: Two things.'])
      expect(run.conversation().title).to.equal(FIRST_QUESTION)
    })

    it('still edits the answers of a card turn that follows an earlier card turn', async () => {
      const run = await start({ edit: 'What changed in v2?', turn: 'card', cardTurnBefore: true })

      run.ai.send('RUN_FINISHED', finalAnswer('Two things.'))
      await end(run)

      expect(rowsOf(run).slice(-2)).to.deep.equal(['user_query: What changed in v2?', 'bot_response: Two things.'])
      expect(rowsOf(run)).to.have.length(7)
    })
  })
})
