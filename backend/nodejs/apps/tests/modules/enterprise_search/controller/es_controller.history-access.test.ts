import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { InMemoryChatStore, oid, settle, streamCalled } from './chat-test-harness'
import { logged, startChatTurnHarness } from '../../agent-harness/support/chat-turn-harness'
import { recordCitation } from '../../agent-harness/support/citations'
import { AGENT_KEY, appConfig, finalAnswer, Flow, flows, ORG, OWNER, Prepared, Run, sendAgain, startStream } from './streaming-flows'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import Citation from '../../../../src/modules/enterprise_search/schema/citation.schema'
import { RedactedRecord } from '../../../../src/modules/enterprise_search/schema/redacted.record.schema'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { guardedProject } from '../helpers/guarded-chat'

/**
 * The earlier turns the AI service is sent follow what the asker can open when the turn starts, on every route that
 * sends them: an answer of theirs that names no source goes with nothing once a record its run read is closed to them,
 * and so does one that was given it. An answer built on neither goes as its text.
 */

const PLAN = 'rec-plan'
const FACT = 'The launch room is Birch.'
const OTHER = 'The fair opens in May.'
const PROJECT = oid()
const NONE = { recordIds: [], complete: true }
const READ = { recordIds: [PLAN], complete: true }

const flowNamed = (name: string): Flow => flows.find((f) => f.name === name) as Flow

/** The chat of `base` with three earlier answers: one read the plan, one was given it, one neither. */
const withHistory = (base: Flow, chat: Record<string, unknown> = {}, body?: Record<string, unknown>): Flow => ({
  ...base,
  prepare: (store: InMemoryChatStore): Prepared => {
    const session = store.addSession({
      orgId: ORG,
      userId: OWNER,
      initiator: OWNER,
      title: 'Plans',
      sessionType: base.agent ? 'agent' : 'chat',
      ...(base.agent && { agentKey: AGENT_KEY, conversationSource: 'agent_chat' }),
      ...chat,
    })
    const turn = (query: string, content: string, over: Record<string, unknown> = {}) => {
      store.addMessage(session, { messageType: 'user_query', content: query })
      return store.addMessage(session, { messageType: 'bot_response', content, ...over } as never)
    }
    turn('where is it?', FACT, {
      sourcesRead: READ,
      sourcesGiven: NONE,
      parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'knowledgegraph__search', status: 'completed', resultPreview: FACT }],
    })
    turn('and the fair?', OTHER, {
      sourcesRead: NONE,
      sourcesGiven: NONE,
      parts: [{ type: 'tool_call', toolCallId: 'c2', toolName: 'knowledgegraph__search', status: 'completed', resultPreview: 'May' }],
    })
    turn('the room again?', `Again: ${FACT}`, { sourcesRead: NONE, sourcesGiven: { ...NONE, read: [PLAN] } })
    const last = base.regenerate ? turn('thanks', 'You are welcome.', { sourcesRead: NONE, sourcesGiven: NONE }) : undefined
    store.writes.length = 0
    return {
      params: {
        conversationId: String(session._id),
        ...(base.agent && { agentKey: AGENT_KEY }),
        ...(last && { messageId: String(last._id) }),
      },
      body: body ?? (base.regenerate ? {} : { query: 'say it once more' }),
      existing: session,
      ...(last && { replacedMessageId: String(last._id) }),
    }
  },
})

const ROUTES: Record<string, Flow> = {
  'a follow-up': withHistory(flowNamed('addMessageStream')),
  'a follow-up in a project chat': withHistory(flowNamed('addMessageStream'), { projectId: PROJECT }),
  // The harness hands every turn of a project chat to this route, the ones that ask for it too.
  'a follow-up in a project chat that asks for the harness': withHistory(
    flowNamed('addMessageStream'),
    { projectId: PROJECT },
    { query: 'say it once more', harness: 'durable' },
  ),
  'a follow-up in a Compare branch': withHistory(flowNamed('addMessageStream'), { compareOf: oid(), copyOf: oid() }),
  'a follow-up in an agent chat': withHistory(flowNamed('addMessageStreamToAgentConversation')),
  'a regenerated answer': withHistory(flowNamed('regenerateAnswers')),
  'an edited question': withHistory(flowNamed('regenerateAnswers'), {}, { query: 'thanks, and the room?' }),
  'a regenerated answer in an agent chat': withHistory(flowNamed('regenerateAgentAnswers')),
}

interface Sent {
  role: string
  content: string
  tool_results?: Array<{ result?: string }>
}

describe('the history a turn sends the AI service follows what its asker can open now', () => {
  beforeEach(() => {
    accessCheckBreakers.reset()
    registerAppUpstreams(appConfig)
    sinon.stub(ProjectsFeature, 'isEnabled').resolves(false)
    guardedProject({ _id: PROJECT, orgId: ORG, userId: OWNER }, [])
    // No record was removed: one that is closed is closed to the asker only.
    sinon.stub(RedactedRecord, 'find').returns({ lean: async () => [] } as never)
  })
  afterEach(() => {
    accessCheckBreakers.reset()
    registerUpstreams({})
    sinon.restore()
  })

  /** The run of `flow` while the asker can open `open`, and the earlier turns it sent. */
  const send = async (flow: Flow, open: string[], status = 200): Promise<{ run: Run; sent: Sent[]; given: unknown }> => {
    const run = await startStream(
      flow,
      undefined,
      (ai) =>
        ai.replyWith(/\/chat\/records\/access/, (call) => ({
          status,
          body: {
            accessible: ((call.body.recordIds as string[] | undefined) ?? []).filter((id) => open.includes(id)),
            accessibleUrls: [],
            unmatchedUrls: [],
          },
        })),
      { wait: false },
    )
    await streamCalled(run.ai, 1)
    expect(run.ai.streamCalls).to.have.length(1)
    const { previousConversations: sent, sourcesGiven: given } = run.ai.streamCalls[0]?.body as {
      previousConversations: Sent[]
      sourcesGiven?: unknown
    }
    run.ai.send('RUN_FINISHED', finalAnswer('Noted.'))
    run.ai.finish()
    await run.done
    await settle()
    return { run, sent, given }
  }
  const answers = (sent: Sent[]) => sent.filter((t) => t.role === 'bot_response').slice(0, 3)

  for (const [route, flow] of Object.entries(ROUTES)) {
    it(`${route}: what read or was given the closed record goes with nothing, the rest as text`, async () => {
      const { run, sent, given } = await send(flow, [])

      expect(JSON.stringify(sent)).to.not.include(FACT)
      expect(answers(sent).map((t) => t.content)).to.deep.equal(['', OTHER, ''])
      expect(sent.some((t) => t.tool_results !== undefined)).to.equal(false)
      expect(sent.map((t) => t.content)).to.include('the room again?')
      // Nor is the new answer judged by what it was not given.
      expect(JSON.stringify(run.answer()?.sourcesGiven)).to.not.include(PLAN)
      expect(given).to.deep.equal({ recordIds: [], complete: true })
    })

    it(`${route}: while the record is open to them, all of it goes as stored`, async () => {
      const { run, sent, given } = await send(flow, [PLAN])

      expect(answers(sent).map((t) => t.content)).to.deep.equal([FACT, OTHER, `Again: ${FACT}`])
      expect(answers(sent)[0]?.tool_results?.[0]?.result).to.equal(FACT)
      // The first names no source, so what its run read counts for the asker too.
      expect(run.answer()?.sourcesGiven).to.deep.include({ recordIds: [PLAN] })
      // The AI service is told too: a file this turn makes can repeat those answers.
      expect(given).to.deep.equal({ recordIds: [PLAN], complete: true })
    })
  }

  describe('an answer made from a cited one keeps what it was given, and goes with it', () => {
    const named = { kb: [{ id: 'kb-plans', name: 'Plans', nodeType: 'kb', mentioned: false }] }
    const cited = (chat: Record<string, unknown>, appliedFilters: Record<string, unknown> | undefined, asked: Record<string, unknown>): Flow => ({
      ...flowNamed('addMessageStream'),
      prepare: (store: InMemoryChatStore): Prepared => {
        const session = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'Plans', sessionType: 'chat', ...chat })
        const { metadata, ...citation } = recordCitation(PLAN, 1)
        const stored = store.addCitation({ ...citation, metadata: { ...(metadata as object), orgId: String(ORG) } })
        sinon.stub(Citation, 'find').returns({ select: () => ({ lean: async () => store.citations.map((c) => c.toObject()) }) } as never)
        store.addMessage(session, { messageType: 'user_query', content: 'where is it?', ...(appliedFilters && { appliedFilters }) })
        store.addMessage(session, {
          messageType: 'bot_response',
          content: FACT,
          citations: [{ citationId: stored._id }],
          sourcesRead: READ,
          sourcesGiven: NONE,
        } as never)
        store.writes.length = 0
        return { params: { conversationId: String(session._id) }, body: { query: 'in other words', ...asked }, existing: session }
      },
    })

    const chats: Record<string, [Record<string, unknown>, Record<string, unknown>]> = {
      'a project chat': [{ projectId: PROJECT }, {}],
      'a project chat that asks for the harness': [{ projectId: PROJECT }, { harness: 'durable' }],
      'an ordinary chat': [{}, {}],
    }
    for (const [chat, [fields, asked]] of Object.entries(chats)) {
      for (const [sent, filters] of Object.entries({ 'sources named': named, 'no source named': undefined })) {
        it(`${chat}, ${sent}: stored with the source of the first, and given to no later turn once that is closed`, async () => {
          let open = [PLAN, 'kb-plans']
          const flow = cited(fields, filters, asked)
          const run = await startStream(
            flow,
            undefined,
            (ai) =>
              ai.replyWith(/\/chat\/records\/access/, (call) => ({
                status: 200,
                body: {
                  accessible: ((call.body.recordIds as string[] | undefined) ?? []).filter((id) => open.includes(id)),
                  accessibleUrls: [],
                  unmatchedUrls: [],
                },
              })),
            { wait: false },
          )
          await streamCalled(run.ai, 1)
          run.ai.send('RUN_FINISHED', finalAnswer(`Put differently: ${FACT}`))
          run.ai.finish()
          await run.done
          await settle()
          expect((run.answer()?.sourcesGiven as { recordIds: string[] }).recordIds).to.deep.equal([PLAN])

          open = ['kb-plans']
          run.prepared.body = { query: 'where was it?', ...asked }
          const next = sendAgain(flow, run)
          await streamCalled(run.ai, 2)
          run.ai.send('RUN_FINISHED', finalAnswer('Noted.'))
          run.ai.finish()
          await next.done
          await settle()

          const sent = (run.ai.streamCalls[1]?.body as { previousConversations: Sent[] }).previousConversations
          expect(answers(sent).map((t) => t.content)).to.deep.equal(['', ''])
          expect(JSON.stringify(sent)).to.not.include(FACT)
        })
      }
    }
  })

  for (const base of ['addMessageStream', 'regenerateAnswers']) {
    it(`${base}: a project's own source is not its asker's pick, one they named and one picked in an ordinary chat are`, async () => {
      const pick = (id: string, mentioned: boolean) => ({ id, name: id, nodeType: 'kb', mentioned })
      for (const [chat, expected] of [
        [{ projectId: PROJECT }, ['kb-named']],
        [{}, ['kb-named', 'kb-project']],
      ] as const) {
        const flow = withHistory(flowNamed(base), chat)
        const prepare = (store: InMemoryChatStore): Prepared => {
          const prepared = flow.prepare(store)
          store.messages[0]?.set('appliedFilters', { kb: [pick('kb-project', false), pick('kb-named', true)] })
          return prepared
        }
        const { run } = await send({ ...flow, prepare }, [PLAN, 'kb-project', 'kb-named'])
        expect((run.answer()?.sourcesGiven as { picked?: string[] }).picked).to.deep.equal(expected)
        sinon.restore()
        sinon.stub(ProjectsFeature, 'isEnabled').resolves(false)
        guardedProject({ _id: PROJECT, orgId: ORG, userId: OWNER }, [])
        sinon.stub(RedactedRecord, 'find').returns({ lean: async () => [] } as never)
      }
    })
  }

  for (const base of ['addMessageStream', 'regenerateAnswers']) {
    for (const [name, chat, expected] of [
      ['a project chat', { projectId: PROJECT }, ['kb-named']],
      ['an ordinary chat', {}, ['kb-named', 'kb-project']],
    ] as const) {
      it(`${base}, ${name}: which closed sources the question itself picked`, async () => {
        const pick = (id: string, mentioned: boolean) => ({ id, name: id, nodeType: 'kb', mentioned })
        const appliedFilters = { kb: [pick('kb-project', false), pick('kb-named', true)] }
        const flow = withHistory(flowNamed(base), chat, base === 'addMessageStream' ? { query: 'say it once more', appliedFilters } : undefined)
        const prepare = (store: InMemoryChatStore): Prepared => {
          const prepared = flow.prepare(store)
          if (base === 'regenerateAnswers') store.messages.filter((m) => m.get('messageType') === 'user_query').at(-1)?.set('appliedFilters', appliedFilters)
          return prepared
        }
        const { run } = await send({ ...flow, prepare }, [PLAN])
        expect((run.answer()?.sourcesGiven as { unopened?: string[] }).unopened).to.deep.equal(expected)
      })
    }
  }


  for (const base of ['streamChat', 'addMessageStream']) {
    it(`${base}: an answer names a source its run searches that its question does not show`, async () => {
      const flow = flowNamed(base)
      const prepare = (store: InMemoryChatStore): Prepared => {
        const prepared = flow.prepare(store)
        const body = {
          ...prepared.body,
          appliedFilters: { apps: [], kb: [] },
          filters: { apps: [], kb: ['kb-sent', 'kb-closed'] },
          recordIds: ['rec-closed'],
        }
        return { ...prepared, body }
      }
      const { run } = await send({ ...flow, prepare }, ['kb-sent'])
      expect(run.answer()?.sourcesGiven).to.deep.include({ picked: ['kb-sent'], unopened: ['kb-closed', 'rec-closed'] })
    })
  }

  it('a regenerated answer names the sources it searches that its question is not stored with', async () => {
    const pick = (id: string) => ({ id, name: id, nodeType: 'kb' })
    for (const [stored, expected] of [
      [['kb-stored', 'kb-both'], ['kb-sent']],
      [[], ['kb-both', 'kb-sent']],
    ] as const) {
      const flow = withHistory(flowNamed('regenerateAnswers'), {}, { filters: { apps: [], kb: ['kb-both'] }, recordIds: ['kb-sent'] })
      const prepare = (store: InMemoryChatStore): Prepared => {
        const prepared = flow.prepare(store)
        if (stored.length > 0) store.messages.at(-2)?.set('appliedFilters', { kb: stored.map(pick) })
        return prepared
      }
      const { run } = await send({ ...flow, prepare }, [PLAN, 'kb-stored', 'kb-both', 'kb-sent'])
      expect((run.answer()?.sourcesGiven as { picked?: string[] }).picked).to.deep.equal(expected)
      sinon.restore()
      sinon.stub(ProjectsFeature, 'isEnabled').resolves(false)
      guardedProject({ _id: PROJECT, orgId: ORG, userId: OWNER }, [])
      sinon.stub(RedactedRecord, 'find').returns({ lean: async () => [] } as never)
    }
  })

  it('an old chat that never recorded what its answers read: while nothing is lost, their text goes and their results do not', async () => {
    const base = flowNamed('addMessageStream')
    const { sent } = await send(
      {
        ...base,
        prepare: (store: InMemoryChatStore): Prepared => {
          const session = store.addSession({ orgId: ORG, userId: OWNER, initiator: OWNER, title: 'Plans', sessionType: 'chat' })
          store.addMessage(session, { messageType: 'user_query', content: 'where is it?' })
          store.addMessage(session, {
            messageType: 'bot_response',
            content: 'In the plan.',
            parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'knowledgegraph__search', status: 'completed', resultPreview: FACT }],
          } as never)
          return { params: { conversationId: String(session._id) }, body: { query: 'and?' }, existing: session }
        },
      },
      [PLAN],
    )
    expect(answers(sent).map((t) => t.content)).to.deep.equal(['In the plan.'])
    expect(JSON.stringify(sent)).to.not.include(FACT)
  })

  for (const [route, flow] of Object.entries(ROUTES)) {
    it(`${route}: a check that gives no answer leaves them out as well`, async () => {
      const { sent } = await send(flow, [], 500)
      expect(JSON.stringify(sent)).to.not.include(FACT)
      expect(answers(sent)[1]?.content).to.equal(OTHER)
    })
  }

  // A turn whose earlier answers could not be checked is admitted nowhere: it goes on to these routes, which make
  // their own check of the same history before anything is sent.
  for (const [route, path] of [
    ['a follow-up', (p: Prepared) => `/conversations/${p.params['conversationId']}/messages/stream`],
    ['a regenerated answer', (p: Prepared) => `/conversations/${p.params['conversationId']}/message/${p.params['messageId']}/regenerate`],
  ] as Array<[string, (p: Prepared) => string]>) {
    for (const [check, status] of [
      ['answers', 200],
      ['fails too', 500],
    ] as const) {
      it(`${route} whose admission could not check the history: the second check ${check}, and the closed record's answers go with nothing`, async () => {
        const flow = ROUTES[route] as Flow
        const prepared = flow.prepare(new InMemoryChatStore())
        const http = await startChatTurnHarness({
          publicSurface: 'web',
          senderHistory: async () => {
            throw new Error('the access service did not answer')
          },
        })
        try {
          const reply = await http.post(path(prepared), 'session', {
            ...(prepared.replacedMessageId === undefined && { query: 'say it once more' }),
            chatMode: 'internal_search',
          })
          expect(await reply.text()).to.equal('legacy')
          expect(logged(http.lines, 'run.history_check_failed'), 'the first check failed').to.have.length(1)
          expect(logged(http.lines, 'admission.legacy').map((line) => line['reason'])).to.deep.equal(['admission_unavailable'])
        } finally {
          await http.close()
        }

        const { sent } = await send(flow, [], status)
        expect(JSON.stringify(sent)).to.not.include(FACT)
        expect(answers(sent).map((t) => t.content)).to.deep.equal(['', OTHER, ''])
      })
    }
  }
})
