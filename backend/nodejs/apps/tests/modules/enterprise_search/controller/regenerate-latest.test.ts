import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as controller from '../../../../src/modules/enterprise_search/controller/es_controller'
import * as handOvers from '../../../../src/libs/repositories/conversation/hand-overs/mongo'
import { FakeAIBackend, FakeSSEResponse, InMemoryChatStore, settle } from './chat-test-harness'
import { AGENT_KEY, ORG, OWNER, Flow, appConfig, finalAnswer, flows, seedConversation, sendAgain, startStream } from './streaming-flows'
import { turnDeps } from '../helpers/turn-deps'
import { withOwnerGrant } from '../helpers/conversation-grant'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { inRequestOrg } from '../../../helpers/request-org-context'
import { FOREIGN_TURN_STUB } from '../../../../src/modules/agent-harness/domain/session-audience'

/** The answer a regenerate targets is the newest answer, then its question, however many rows came after them. */

const LATER_ROWS = 50

function world(agent: boolean) {
  const store = new InMemoryChatStore()
  const ai = new FakeAIBackend()
  store.install()
  ai.install()
  const { session, botId } = seedConversation(store, agent)
  return { store, ai, session, botId }
}

function regenerate(w: ReturnType<typeof world>, agent: boolean, messageId: string, body: Record<string, unknown> = {}) {
  const res = new FakeSSEResponse()
  const next = sinon.stub()
  const req = withOwnerGrant({
    headers: { authorization: 'Bearer token' },
    params: { conversationId: String(w.session._id), messageId, ...(agent && { agentKey: AGENT_KEY }) },
    body,
    query: {},
    user: { userId: OWNER, orgId: ORG },
    context: { requestId: 'req-regenerate' },
  })
  const handler = agent ? controller.regenerateAgentAnswers(appConfig, turnDeps()) : controller.regenerateAnswers(appConfig, turnDeps())
  // Behind the auth middleware, in the owner's org.
  const done = inRequestOrg(handler)(req as never, res as never, next as never)
  return { res, next, done }
}

const EARLIER = 'e'.repeat(24)
const EXCERPT = 'The figure is HERON-7.'
const QUOTED = `Quoted excerpt:\n"""\n${EXCERPT}\n"""\n\n`
const NOTHING_OPEN =
  'Nothing in your selection is available to search. The items may have been removed, or you may no longer have access to them.'
const source = (id: string) => ({ id, name: `Name of ${id}`, nodeType: 'app', connector: 'DRIVE' })

/** The last turn's question, and an answer to it; `by` asked it, the owner when nobody is named. */
function lastTurn(w: ReturnType<typeof world>, question: Record<string, unknown>, by?: string): string {
  w.store.addMessage(w.session, { messageType: 'user_query', ...question, ...(by && { authorUserId: by }) } as never)
  return String(w.store.addMessage(w.session, { messageType: 'bot_response', content: 'Their answer.', ...(by && { requestedBy: by }) } as never)._id)
}

/** What the owner can open: null when that can't be checked. */
const opens = (ids: string[] | null) =>
  configureVisibility({
    labelRule: async () => true,
    readable: async (_who, asked) => ({ readable: new Set(ids ?? []), asked: new Set(ids === null ? [] : asked), deleted: new Set<string>(), failed: ids === null, validUntil: Date.now() + 30_000 }),
  })

describe('regenerate the latest answer', () => {
  afterEach(() => resetVisibility())
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => registerUpstreams({}))
  afterEach(() => sinon.restore())

  for (const agent of [false, true]) {
    describe(agent ? 'regenerateAgentAnswers' : 'regenerateAnswers', () => {
      it(`an answer followed by ${LATER_ROWS} other rows is still the latest, and is regenerated in place`, async () => {
        const w = world(agent)
        for (let i = 0; i < LATER_ROWS; i += 1) w.store.addMessage(w.session, { messageType: 'system', content: `line ${i}` })
        const run = regenerate(w, agent, w.botId)
        await settle()

        expect(w.ai.streamCalls, 'the AI service is asked again').to.have.length(1)
        w.ai.send('RUN_FINISHED', finalAnswer('A fresh answer.'))
        w.ai.finish()
        await run.done
        await settle()

        expect(run.res.eventsOf('RUN_ERROR')).to.deep.equal([])
        const answer = w.store.messagesOf(w.session._id).find((m) => String(m._id) === w.botId)
        expect(answer?.content).to.equal('A fresh answer.')
        expect(w.store.messagesOf(w.session._id)).to.have.length(2 + LATER_ROWS)
      })

      // Try again on a failed answer asked the question again as a new message,
      // and the failed one stayed above it. A failed run's row is the newest answer: it is redone in its place.
      it("a failed run's row is redone in its place: the question shows once, and nothing of the failure is kept", async () => {
        const w = world(agent)
        w.store.addMessage(w.session, { messageType: 'user_query', content: 'And now?' })
        const failed = w.store.addMessage(w.session, { messageType: 'error', content: 'The model provider limited requests.' })
        for (let i = 0; i < 3; i += 1) w.store.addMessage(w.session, { messageType: 'system', content: `line ${i}` })
        const before = w.store.messagesOf(w.session._id).length
        const run = regenerate(w, agent, String(failed._id))
        await settle()

        expect(w.ai.streamCalls, 'the AI service is asked again').to.have.length(1)
        w.ai.send('RUN_FINISHED', finalAnswer('A fresh answer.'))
        w.ai.finish()
        await run.done
        await settle()

        expect(run.res.eventsOf('RUN_ERROR')).to.deep.equal([])
        const rows = w.store.messagesOf(w.session._id)
        expect(rows).to.have.length(before)
        const answer = rows.find((m) => String(m._id) === String(failed._id))
        expect(answer?.messageType).to.equal('bot_response')
        expect(answer?.content).to.equal('A fresh answer.')
        expect(answer?.seq).to.equal(failed.seq)
        expect(rows.filter((m) => m.messageType === 'user_query' && m.content === 'And now?')).to.have.length(1)
        expect(answer?.labelHistory ?? []).to.deep.equal([])
      })

      it("a regenerate's date bounds reach the AI service, and none are sent without them", async () => {
        const dates = { createdAfter: '2025-01-01', createdBefore: '2025-03-31', modifiedAfter: '2025-02-01T00:00:00Z' }
        const w = world(agent)
        const run = regenerate(w, agent, w.botId, dates)
        await settle()
        expect(w.ai.streamCalls).to.have.length(1)
        expect(w.ai.streamCalls[0]?.body as Record<string, unknown>).to.include(dates)
        w.ai.send('RUN_FINISHED', finalAnswer('A fresh answer.'))
        w.ai.finish()
        await run.done
        await settle()
      })

      it('a regenerate without date bounds sends none', async () => {
        const plain = world(agent)
        const again = regenerate(plain, agent, plain.botId)
        await settle()
        const sent = plain.ai.streamCalls[0]?.body as Record<string, unknown>
        for (const key of ['createdAfter', 'createdBefore', 'modifiedAfter', 'modifiedBefore']) expect(sent).to.not.have.property(key)
        plain.ai.send('RUN_FINISHED', finalAnswer('A fresh answer.'))
        plain.ai.finish()
        await again.done
      })

      describe("another person's question, asked again by the owner", () => {
        const asked = { content: `${QUOTED}And for contractors?`, appliedFilters: { apps: [source('app-open'), source('app-closed')], kb: [], people: [{ roles: ['author'], ids: ['person-1'], labels: ['Priya Shah'] }] } }

        it('searches only the sources that are open to the owner, whatever the page sends, and asks without the excerpt', async () => {
          for (const sent of [{ apps: [], kb: [] }, { apps: ['app-other'], kb: ['kb-other'] }, undefined]) {
            opens(['app-open'])
            const w = world(agent)
            const run = regenerate(w, agent, lastTurn(w, asked, EARLIER), sent && { filters: sent })
            await settle()
            expect(w.ai.streamCalls).to.have.length(1)
            const body = w.ai.streamCalls[0]?.body as { query: string; filters: Record<string, unknown> }
            expect(body.query).to.equal('And for contractors?')
            expect(body.filters).to.deep.equal({ apps: ['app-open'], kb: [], people: [{ roles: ['author'], ids: ['person-1'] }] })
            expect(JSON.stringify(body)).to.not.contain('HERON-7').and.not.contain('app-closed').and.not.contain('Priya Shah')
            w.ai.finish()
            await run.done
            sinon.restore()
          }
        })

        for (const edit of [undefined, 'And for interns?']) {
          it(`${edit === undefined ? 'regenerated' : 'edited'}: nothing of its excerpt and closed sources is sent, streamed or stored in the new answer`, async () => {
            opens(['kb-open', 'kb-other'])
            const w = world(agent)
            const appliedFilters = { apps: [], kb: [source('kb-closed'), source('kb-open')] }
            const command = { name: 'recap', version: '1', contentDigest: 'c', args: { about: 'TYPED-9' }, typed: '/recap TYPED-9', owner: 'org' }
            lastTurn(w, { content: `${QUOTED}What was first?`, appliedFilters, command }, EARLIER)
            const answerId = lastTurn(w, { content: `${QUOTED}And for contractors?`, appliedFilters, command }, EARLIER)
            const handedOver = [{ from: EARLIER, seq: w.store.messagesOf(w.session._id).length }]
            sinon.stub(handOvers, 'handedOverChats').resolves(new Map([[String(w.session._id), { ownerId: String(OWNER), handedOver }]]))
            const run = regenerate(w, agent, answerId, { filters: { apps: [], kb: ['kb-other'] }, ...(edit !== undefined && { query: edit }) })
            await settle()
            expect(w.ai.streamCalls).to.have.length(1)
            const sent = w.ai.streamCalls[0]?.body as { query: string; filters: Record<string, unknown>; previousConversations: Array<{ content: string }> }
            expect(sent.query).to.equal(edit ?? 'And for contractors?')
            expect(sent.filters.kb).to.deep.equal(['kb-open'])
            // Everything before it was said while the chat was the earlier owner's: another person's turns, so placeholders only.
            expect(sent.previousConversations.map((turn) => turn.content)).to.deep.equal([FOREIGN_TURN_STUB, FOREIGN_TURN_STUB])
            expect(JSON.stringify(sent.previousConversations)).to.not.contain('What was first?').and.not.contain('Their answer.')
            // The access check itself asks about the closed source by its id; nothing else is sent it.
            const isAccessCheck = (url: string) => url.endsWith('/api/v1/chat/records/access')
            for (const call of w.ai.calls) {
              for (const kept of ['HERON-7', 'TYPED-9', ...(isAccessCheck(call.url) ? [] : ['kb-closed'])])
                expect(JSON.stringify(call.body), call.url).to.not.contain(kept)
            }

            const args = JSON.stringify({ query: sent.query, filters: sent.filters })
            const step = { type: 'tool_call', toolCallId: 'c1', toolName: 'search', args, argsSummary: `Search ${args}`, status: 'completed' }
            const final = finalAnswer(`On ${sent.query}`)
            w.ai.send('RUN_FINISHED', { ...final, result: { ...(final.result as object), parts: [step, { type: 'text', content: `On ${sent.query}`, isFinal: true }] } })
            w.ai.finish()
            await run.done
            await settle()

            expect(run.res.eventsOf('RUN_ERROR')).to.deep.equal([])
            const answer = w.store.messagesOf(w.session._id).find((m) => String(m._id) === answerId)
            expect(answer?.content).to.equal(`On ${sent.query}`)
            expect(JSON.stringify(answer?.parts)).to.contain('kb-open')
            for (const held of [JSON.stringify(answer), run.res.body]) expect(held).to.not.contain('HERON-7').and.not.contain('kb-closed')
            // What the chat judges the new answer by: who asked, which question, and the picks an edit stores.
            const question = w.store.messagesOf(w.session._id).filter((m) => m.messageType === 'user_query').at(-1)
            expect([String(answer?.requestedBy), String(answer?.inReplyTo)]).to.deep.equal([String(OWNER), String(question?._id)])
            const stored = edit === undefined ? ['kb-closed', 'kb-open'] : ['kb-open']
            expect((question?.appliedFilters as { kb: Array<{ id?: string }> }).kb.map((pick) => pick.id)).to.deep.equal(stored)
          })
        }

        for (const [when, open, edit] of [
          ['none of its sources is open', [], undefined],
          ['none of its sources is open and its words are edited', [], 'And for interns?'],
          ['access could not be checked', null, undefined],
        ] as const) {
          it(`is refused when ${when}, and the answer stays`, async () => {
            opens(open as string[] | null)
            const w = world(agent)
            const answerId = lastTurn(w, asked, EARLIER)
            const run = regenerate(w, agent, answerId, { filters: { apps: [], kb: [] }, ...(edit !== undefined && { query: edit }) })
            await run.done
            await settle()
            expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.equal(NOTHING_OPEN)
            expect(w.store.messagesOf(w.session._id).filter((m) => m.messageType === 'user_query').at(-1)?.content).to.equal(asked.content)
            expect(w.ai.streamCalls).to.deep.equal([])
            expect(w.store.messagesOf(w.session._id).find((m) => String(m._id) === answerId)?.content).to.equal('Their answer.')
          })
        }

        it('is refused when it holds only an excerpt', async () => {
          opens([])
          const w = world(agent)
          const run = regenerate(w, agent, lastTurn(w, { content: QUOTED }, EARLIER))
          await run.done
          await settle()
          expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.equal('No user query found to regenerate response')
          expect(w.ai.streamCalls).to.deep.equal([])
        })

        it('edited, asks the new words of the same open sources', async () => {
          opens(['app-open'])
          const w = world(agent)
          const run = regenerate(w, agent, lastTurn(w, asked, EARLIER), { query: 'And for interns?', filters: { apps: [], kb: [] } })
          await settle()
          const body = w.ai.streamCalls[0]?.body as { query: string; filters: Record<string, unknown> }
          expect(body.query).to.equal('And for interns?')
          expect(body.filters.apps).to.deep.equal(['app-open'])
          w.ai.finish()
          await run.done
        })
      })

      it("the owner's own question is asked as stored, with the filters sent", async () => {
        opens([])
        const w = world(agent)
        const run = regenerate(w, agent, lastTurn(w, { content: `${QUOTED}And for contractors?`, appliedFilters: { apps: [source('app-1')], kb: [] } }), { filters: { apps: ['app-1'], kb: [] } })
        await settle()
        const body = w.ai.streamCalls[0]?.body as { query: string; filters: Record<string, unknown> }
        expect(body.query).to.equal(`${QUOTED}And for contractors?`)
        expect(body.filters).to.deep.equal({ apps: ['app-1'], kb: [] })
        w.ai.finish()
        await run.done
      })

      it("a source the owner's own question holds without its id is closed: the open ones are searched, and none is refused", async () => {
        opens([])
        const closed = { redacted: true, name: 'Restricted source' }
        const some = world(agent)
        const run = regenerate(some, agent, lastTurn(some, { content: 'And now?', appliedFilters: { apps: [closed, source('app-1')] } }), { filters: { apps: [], kb: [] } })
        await settle()
        expect((some.ai.streamCalls[0]?.body as { filters: Record<string, unknown> }).filters.apps).to.deep.equal(['app-1'])
        some.ai.finish()
        await run.done
        sinon.restore()

        const none = world(agent)
        const refused = regenerate(none, agent, lastTurn(none, { content: 'And now?', appliedFilters: { apps: [closed] } }), { filters: { apps: [], kb: [] } })
        await refused.done
        await settle()
        expect(refused.res.eventsOf('RUN_ERROR')[0]?.data.message).to.equal(NOTHING_OPEN)
        expect(none.ai.streamCalls).to.deep.equal([])
      })

      it('the latest answer named in upper case is still the latest', async () => {
        const w = world(agent)
        const run = regenerate(w, agent, w.botId.toUpperCase())
        await settle()

        expect(run.res.eventsOf('RUN_ERROR')).to.deep.equal([])
        expect(w.ai.streamCalls, 'the AI service is asked again').to.have.length(1)
        w.ai.finish()
        await run.done
      })

      it('an answer older than a failed run is not the newest one, and is refused', async () => {
        const w = world(agent)
        w.store.addMessage(w.session, { messageType: 'user_query', content: 'And now?' })
        w.store.addMessage(w.session, { messageType: 'error', content: 'The model provider limited requests.' })
        const run = regenerate(w, agent, w.botId)
        await run.done
        await settle()

        expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.equal('Can only regenerate the last message in the conversation')
        expect(w.ai.streamCalls).to.deep.equal([])
      })

      it('an older answer is refused, even when the newest one sits behind many other rows', async () => {
        const w = world(agent)
        w.store.addMessage(w.session, { messageType: 'user_query', content: 'And now?' })
        w.store.addMessage(w.session, { messageType: 'bot_response', content: 'The newest answer.' })
        for (let i = 0; i < LATER_ROWS; i += 1) w.store.addMessage(w.session, { messageType: 'system', content: `line ${i}` })
        const run = regenerate(w, agent, w.botId)
        await run.done
        await settle()

        expect(run.res.eventsOf('RUN_ERROR')[0]?.data.message).to.equal('Can only regenerate the last message in the conversation')
        expect(w.ai.streamCalls).to.deep.equal([])
      })
    })
  }
})

describe('regenerate: what the asker brought with the question', () => {
  beforeEach(() => registerAppUpstreams(appConfig))
  afterEach(() => {
    registerUpstreams({})
    sinon.restore()
  })

  /** What the AI service is sent for a first turn, and for the regenerate of its answer. */
  async function sentTwice(ordinary: string, regenerated: string) {
    const named = (name: string) => flows.find((f) => f.name === name) as Flow
    const body = {
      query: 'Summarise it',
      appliedFilters: { records: [{ id: 'r1', name: 'Plan', nodeType: 'file', mentioned: true }, { id: 'r2', name: 'Picked', nodeType: 'file' }] },
      attachments: [{ recordId: 'up', recordName: 'notes.pdf', mimeType: 'application/pdf' }],
    }
    const first = named(ordinary)
    const run = await startStream({ ...first, prepare: (store) => ({ ...first.prepare(store), body }) })
    run.ai.send('RUN_FINISHED', finalAnswer('Done.'))
    run.ai.finish()
    await run.res.ended
    await settle()
    const params = { ...run.prepared.params, conversationId: String(run.conversation()._id), messageId: String(run.answer()?._id) }
    const again = sendAgain(named(regenerated), { ...run, prepared: { params, body: {} } })
    await again.done
    await settle()
    const sent = run.ai.calls.filter((call) => /\/chat\/stream$/.test(call.url)).map((call) => call.body)
    expect(sent, JSON.stringify(again.res.eventsOf('RUN_ERROR'))).to.have.length(2)
    return sent.map((payload) => payload.askerSources)
  }

  it("an agent's turn asked again tells what its question brought, as the first one did", async () => {
    expect(await sentTwice('streamAgentConversation', 'regenerateAgentAnswers')).to.deep.equal([['r1', 'up'], ['r1', 'up']])
  })

  it("an assistant's turn tells nothing of it, asked again too", async () => {
    expect(await sentTwice('streamChat', 'regenerateAnswers')).to.deep.equal([undefined, undefined])
  })
})
