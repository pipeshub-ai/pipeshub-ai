import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controllerModule from '../../../../src/modules/enterprise_search/controller/es_controller'
import type { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal'
import type { ActionJournal } from '../../../../src/modules/agent-harness/application/started-actions'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { behindGuard, realGuards } from '../helpers/guarded-chat'
import { turnDeps } from '../helpers/turn-deps'
import { ORG, OWNER, appConfig, finalAnswer, startStream, type Flow, type StreamHandler } from './streaming-flows'
import { settle, type InMemoryChatStore } from './chat-test-harness'

const ACTED = 'run-acted'
const READ = 'run-read'
/** A run of the harness whose journal is gone. */
const ERASED = 'run-erased'
const CARD_ANSWERS = 'User selections:\n1. "What do you enjoy?" → Pop'

/** The journal of two runs of this chat's organisation: one created an issue, one only read. */
const journal: ActionJournal<unknown> = {
  hasRun: async (orgId, runId) => orgId === String(ORG) && [ACTED, READ, ERASED].includes(runId),
  readRun: async (orgId, runId, afterSeq) => {
    if (orgId !== String(ORG) || afterSeq > 0 || (runId !== ACTED && runId !== READ)) return []
    const effect = runId === ACTED ? 'write' : 'read'
    return [
      { type: 'run.admitted', runId, seq: 1, data: {} },
      { type: 'tool.intent', runId, seq: 2, data: { invocationId: 't1.0', effect, sink: { egress: 'external' } } },
    ] as unknown as JournalEvent[]
  },
}

type Row = Record<string, unknown>

/** The hidden chat in which another model answered `question`: a copy of what came before it, then its turn. */
const compared = (
  store: InMemoryChatStore,
  chat: ReturnType<InMemoryChatStore['addSession']>,
  question: ReturnType<InMemoryChatStore['addMessage']>,
  answer: Row,
  running = false,
): void => {
  const branch = store.addSession({
    orgId: ORG,
    userId: OWNER,
    initiator: OWNER,
    title: 'Issues',
    sessionType: 'chat',
    compareOf: chat._id,
    compareFromMessageId: question._id,
    metadata: { compareFromSeq: question.seq },
    ...(running && { status: 'Inprogress' }),
  } as never)
  for (const row of store.messagesOf(chat._id)) {
    if ((row.seq as number) < question.seq) store.addMessage(branch, { messageType: row.messageType, content: row.content } as never)
  }
  store.addMessage(branch, { messageType: 'user_query', content: question.content } as never)
  store.addMessage(branch, { messageType: 'bot_response', content: 'Created it too.', ...answer } as never)
}

/** The last answer asked again by today's loop; `card`: the turn went through a question card, answered; `other`: what another model answered to the question of turn `of` (default the last). */
const flow = (options: { bot: Row; card?: Row; body?: Row; bound?: boolean; other?: Row; of?: 'earlier'; running?: boolean }): Flow => ({
  name: 'regenerateAnswers (an answer a run wrote)',
  handler: (c) =>
    behindGuard(
      realGuards(),
      'regenerate',
      c.regenerateAnswers(appConfig, turnDeps({ runJournal: () => (options.bound === false ? { hasRun: journal.hasRun } : journal) as never })) as StreamHandler,
    ) as StreamHandler,
  prepare: (store) => {
    const session = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'Issues', sessionType: 'chat' })
    if (options.of === 'earlier') {
      const earlier = store.addMessage(session, { messageType: 'user_query', content: 'Hello' })
      compared(store, session, earlier, options.other!)
      store.addMessage(session, { messageType: 'bot_response', content: 'Hi.' } as never)
    }
    const question = store.addMessage(session, { messageType: 'user_query', content: 'Create the issue' })
    if (options.other && options.of === undefined) compared(store, session, question, options.other, options.running)
    if (options.card) {
      store.addMessage(session, {
        messageType: 'bot_response',
        content: 'Which one do you enjoy?',
        tools: [{ toolName: 'ask_user_question' }],
        ...options.card,
      } as never)
      store.addMessage(session, { messageType: 'user_query', content: CARD_ANSWERS })
    }
    const bot = store.addMessage(session, { messageType: 'bot_response', content: 'Created it.', ...options.bot } as never)
    store.writes.length = 0
    return {
      params: { conversationId: String(session._id), messageId: String(bot._id) },
      body: options.body ?? {},
      existing: session,
      replacedMessageId: String(bot._id),
    }
  },
  aiPath: '/api/v1/chat/stream',
  agent: false,
  regenerate: true,
})

const start = async (options: Parameters<typeof flow>[0]) => {
  const run = await startStream(flow(options), controllerModule, undefined, { wait: false })
  await settle()
  return run
}

const refused = async (options: Parameters<typeof flow>[0], words: RegExp): Promise<void> => {
  const run = await start(options)
  expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.match(words)
  expect(run.ai.streamCalls, 'nothing is asked').to.deep.equal([])
  const rows = run.messages().filter((m) => m.removedAt == null)
  expect(rows.at(-1), 'the answer stays').to.include({ content: 'Created it.' })
  expect(rows[0]).to.include({ content: 'Create the issue' })
}

const askedAgain = async (options: Parameters<typeof flow>[0]): Promise<void> => {
  const run = await start(options)
  expect(run.ai.streamCalls).to.have.length(1)
  run.ai.send('RUN_FINISHED', finalAnswer('Again.'))
  run.ai.finish()
  await run.res.ended
  await run.done
  await settle()
}

const ACTION = /reply ran an action\./
const UNKNOWN = /couldn't check whether this reply ran an action/

describe('es_controller: an answer a run wrote, generated again', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  it('is refused when the run acted, regenerated or edited, though its saved steps do not say so', async () => {
    await refused({ bot: { runId: ACTED, parts: [{ type: 'tool_call', toolName: 'jira_create_issue' }] } }, ACTION)
    sinon.restore()
    await refused({ bot: { runId: ACTED }, body: { query: 'Create another issue' } }, ACTION)
  })

  it('is refused for an answer of the chat loop that acted without a card, regenerated or edited, stopped or not', async () => {
    const part = { type: 'tool_call', toolCallId: 'c1', toolName: 'jira_create_issue', status: 'completed', approved: true }
    for (const bot of [{ parts: [part] }, { status: 'stopped', parts: [part] }, { parts: [{ type: 'sub_agent', parts: [part] }] }]) {
      await refused({ bot }, ACTION)
      sinon.restore()
      await refused({ bot, body: { query: 'Create another issue' } }, ACTION)
      sinon.restore()
    }
    await askedAgain({ bot: { parts: [{ ...part, approved: undefined }] } })
  })

  it('is refused when the answer was stopped or failed after the action', async () => {
    await refused({ bot: { runId: ACTED, status: 'stopped' } }, ACTION)
    sinon.restore()
    await refused({ bot: { runId: ACTED, messageType: 'error' } }, ACTION)
  })

  it("is refused when another model's answer to the same question acted, also once a card was answered since", async () => {
    await refused({ bot: { runId: READ }, other: { runId: ACTED } }, ACTION)
    sinon.restore()
    await refused({ bot: {}, card: {}, other: { runId: ACTED } }, ACTION)
    sinon.restore()
    await refused({ bot: {}, other: { runId: ERASED } }, UNKNOWN)
    sinon.restore()
    await refused({ bot: {}, other: { runId: READ }, running: true }, /still being answered/)
    sinon.restore()
    await askedAgain({ bot: {}, other: { runId: READ } })
    sinon.restore()
    await askedAgain({ bot: {}, other: { runId: ACTED }, of: 'earlier' })
  })

  it('is refused when the journal is not there or was never bound', async () => {
    await refused({ bot: { runId: ERASED } }, UNKNOWN)
    sinon.restore()
    await refused({ bot: { runId: READ }, bound: false }, UNKNOWN)
  })

  // The chat loop's answers name a run as well: the id the client sent, which no harness run has.
  for (const [what, bot] of [
    ['a plain answer', {}],
    ['an answer that searched', { parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'search_internal_knowledge', status: 'completed' }] }],
    ['a stopped answer', { status: 'stopped' }],
  ] as [string, Row][]) {
    for (const bound of [false, true]) {
      it(`goes ahead for ${what} of the chat loop, harness ${bound ? 'on' : 'off'}: Try again and Edit`, async () => {
        const answer = { ...bot, runId: '6f0f6b0e-7a53-4b0e-9a55-0c6a3f0f1d11' }
        await askedAgain({ bot: answer, bound })
        sinon.restore()
        await askedAgain({ bot: answer, bound, body: { query: 'Create another issue' } })
      })
    }
  }

  it('goes ahead when the run only read, and for an answer of no run', async () => {
    await askedAgain({ bot: { runId: READ } })
    sinon.restore()
    await askedAgain({ bot: {}, bound: false })
  })

  it('an edit that asks a question card’s turn again is refused for what the turn did before the card', async () => {
    await refused({ bot: { runId: READ }, card: { runId: ACTED }, body: { query: 'Create another issue' } }, ACTION)
    sinon.restore()
    await askedAgain({ bot: { runId: READ }, card: { runId: READ }, body: { query: 'Create another issue' } })
  })
})
