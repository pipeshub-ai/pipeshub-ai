import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import jwt from 'jsonwebtoken'
import {
  connectionLimitOf,
  historyForModel,
  newReadable,
  redactConversationFor,
  redactMessagesFor,
  viewerOf,
  withoutProvenance,
  withShownProvenance,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import * as visibility from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'

/**
 * Result provenance on chat citations (source dates, folder trail, Author, Last modified by) is worked out when a
 * conversation is read, for the person reading it, by the same reader-checked call that decides what they may see.
 * It is never stored, and a record the reader cannot open gets none.
 */

const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const VIEWER = 'cccccccccccccccccccccccc'
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }

const PROV_OK = {
  sourceCreatedAtTimestamp: 1000,
  sourceLastModifiedTimestamp: 2000,
  location: ['Drive', 'Plans'],
  author: { id: 'u-priya', name: 'Priya Rao', isCurrentUser: false },
  lastModifiedBy: { id: VIEWER, name: 'Mei Tan', isCurrentUser: true },
}
const SECRET_PROV = { location: ['Secret folder'], author: { id: 'u-x', name: 'Hidden Person', isCurrentUser: false } }

const cite = (id: string, recordId: string) => ({
  citationId: { _id: id, content: `text of ${recordId}`, chunkIndex: 1, metadata: { recordId, recordName: `${recordId}.pdf`, connector: 'BOX', orgId: ORG } },
})
/** Another person's question turn: per-record redaction shows there (an answer would be hidden whole). */
const peerTurn = () => ({ messageType: 'user_query', senderId: OWNER, content: 'q', citations: [cite('c1', 'rec-ok'), cite('c2', 'rec-no')] })
const ownQuestion = () => ({ _id: 'm1', messageType: 'user_query', senderId: OWNER, content: 'q' })
const ownAnswer = () => ({ _id: 'm2', messageType: 'bot_response', content: 'a [1]', citations: [cite('c1', 'rec-ok'), cite('c3', 'rec-two'), cite('c4', 'rec-three')] })

type Call = { body: any; token: any }
/** The access route: `readable` are readable; provenance is answered for `provided` (even an unreadable one, to prove Node drops it). */
const stubAccess = (readable: string[], provided: Record<string, unknown> = { 'rec-ok': PROV_OK, 'rec-no': SECRET_PROV }) => {
  const calls: Call[] = []
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    const body = this.body ? JSON.parse(this.body) : {}
    const token = jwt.decode(String(this.headers?.authorization ?? this.headers?.Authorization ?? '').replace('Bearer ', ''))
    calls.push({ body, token })
    const asked: string[] = body.recordIds ?? []
    return {
      statusCode: 200,
      data: {
        accessible: readable.filter((r) => asked.includes(r)),
        accessibleUrls: [],
        unmatchedUrls: [],
        ...(body.include?.includes('provenance') && { provenance: provided }),
      },
      msg: '',
    } as any
  })
  return calls
}

const meta = (c: any) => (c.citationData ?? c.citationId)?.metadata
/** A read as the conversation routes make it: the per-record verdicts, then the provenance pass on what they show. */
const readRows = async (viewer: any, rows: any[]) =>
  withShownProvenance(appConfig, viewer, await redactMessagesFor(appConfig, viewer, rows, () => OWNER, { provenance: true }))

describe('chat citations: provenance per viewer at read time', () => {
  afterEach(() => sinon.restore())

  it('shared conversation: viewer without access gets no people or path', async () => {
    stubAccess(['rec-ok'])
    const [m] = await readRows(viewerOf(VIEWER, ORG, null), [peerTurn()])
    const [ok, no] = (m as any).citations
    expect(meta(ok)).to.include({ sourceCreatedAtTimestamp: 1000 })
    expect(meta(ok).location).to.deep.equal(['Drive', 'Plans'])
    expect(meta(ok).author).to.deep.equal(PROV_OK.author)
    expect(no.redacted).to.equal(true)
    const wire = JSON.stringify(m)
    for (const leaked of ['Secret folder', 'Hidden Person', 'rec-no']) expect(wire).to.not.contain(leaked)
  })

  it('isCurrentUser computed for viewer', async () => {
    const calls = stubAccess(['rec-ok'])
    const [m] = await readRows(viewerOf(VIEWER, ORG, null), [peerTurn()])
    // The query service works it out for the user the service token names: the reader, never the owner. The verdict
    // call asks for none; the pass after it asks only for what that call found readable.
    expect(calls).to.have.length(2)
    expect(calls[0]!.body.include).to.equal(undefined)
    expect(calls[1]!.token.userId).to.equal(VIEWER)
    expect(calls[1]!.body.include).to.deep.equal(['provenance'])
    expect(calls[1]!.body.recordIds).to.deep.equal(['rec-ok'])
    expect(meta((m as any).citations[0]).lastModifiedBy.isCurrentUser).to.equal(true)
  })

  it('stored citation unchanged after read', async () => {
    stubAccess(['rec-ok', 'rec-two', 'rec-three'])
    const stored = ownAnswer()
    const before = JSON.parse(JSON.stringify(stored))
    const [m] = await readRows(viewerOf(OWNER, ORG, null), [stored])
    expect(meta((m as any).citations[0]).author).to.deep.equal(PROV_OK.author)
    expect(stored).to.deep.equal(before)
  })

  it('final stream event: one provenance batch per answer', async () => {
    const calls = stubAccess(['rec-ok', 'rec-two', 'rec-three'])
    await redactConversationFor(appConfig, viewerOf(OWNER, ORG, null), { initiator: OWNER, messages: [ownAnswer()] }, { freshIds: ['m2'] })
    const asked = calls.filter((c) => c.body.include !== undefined)
    expect(asked).to.have.length(1)
    expect([...asked[0]!.body.recordIds].sort()).to.deep.equal(['rec-ok', 'rec-three', 'rec-two'])
    expect(asked[0]!.body.include).to.deep.equal(['provenance'])
  })

  it('a record settled earlier is asked again through the reader check, and its verdict is not changed', async () => {
    const known = newReadable()
    known.asked.add('i:rec-ok').add('i:rec-gone')
    known.ids.add('rec-ok')
    // The service now finds neither readable: rec-ok gets no provenance and stays as settled; rec-gone is never asked.
    const calls = stubAccess([])
    // The whole turn, its question first: an answer read without its turn is unconfirmed, whatever its records.
    const conversation = { initiator: OWNER, messages: [ownQuestion(), { ...ownAnswer(), citations: [cite('c1', 'rec-ok')] }] }
    const out: any = await redactConversationFor(appConfig, viewerOf(OWNER, ORG, null), conversation, { known })
    expect(calls).to.have.length(1)
    expect(calls[0]!.body.recordIds).to.deep.equal(['rec-ok'])
    expect(meta(out.messages[1].citations[0]).author).to.equal(undefined)
    expect(known.ids.has('rec-ok')).to.equal(true)
    expect(out.messages[1].answerHidden).to.equal(undefined)
  })

  it('a record settled earlier gets provenance when the same check still finds it readable', async () => {
    const known = newReadable()
    known.asked.add('i:rec-ok')
    known.ids.add('rec-ok')
    stubAccess(['rec-ok'])
    // The whole turn, its question first: an answer read without its turn is unconfirmed, whatever its records.
    const conversation = { initiator: OWNER, messages: [ownQuestion(), { ...ownAnswer(), citations: [cite('c1', 'rec-ok')] }] }
    const out: any = await redactConversationFor(appConfig, viewerOf(OWNER, ORG, null), conversation, { known })
    expect(meta(out.messages[1].citations[0]).author).to.deep.equal(PROV_OK.author)
  })

  it('a viewer whose connected-app limit is unknown is asked for no provenance', async () => {
    const calls = stubAccess(['rec-ok'])
    const [m] = await redactMessagesFor(appConfig, viewerOf(VIEWER, ORG), [peerTurn()] as any[], () => OWNER, { provenance: true })
    expect(calls[0]!.body.include).to.equal(undefined)
    expect(meta((m as any).citations[0]).author).to.equal(undefined)
  })

  it('a connected app limit goes with the check, so the trail stays inside it', async () => {
    const calls = stubAccess(['rec-ok'])
    const limit = connectionLimitOf({ knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: ['r9'] } })
    await readRows(viewerOf(VIEWER, ORG, limit), [peerTurn()])
    const asked = calls.filter((c) => c.body.include !== undefined)
    expect(asked).to.have.length(1)
    expect(asked[0]!.body.connectionLimit).to.deep.equal({ apps: ['app-1'], recordGroups: [], records: ['r9'] })
  })

  it('connectionLimitOf: none for a session, a malformed limit limits to nothing', () => {
    expect(connectionLimitOf({ userId: 'u' })).to.equal(null)
    expect(connectionLimitOf({ knowledgeLimit: null })).to.equal(null)
    expect(connectionLimitOf({ oauthAppKnowledgeLimit: 'everything' })).to.deep.equal({ apps: [], recordGroups: [], records: [] })
    expect(connectionLimitOf({ oauthAppKnowledgeLimit: { apps: ['a', 3] } })).to.deep.equal({ apps: ['a'], recordGroups: [], records: [] })
  })

  it('the history sent to the model never asks for provenance', async () => {
    const calls = stubAccess(['rec-ok', 'rec-two', 'rec-three'])
    const history: any[] = await historyForModel(appConfig, viewerOf(OWNER, ORG, null), [ownAnswer()] as any[], undefined, { agentKey: undefined, ownerId: OWNER })
    expect(calls[0]!.body.include).to.equal(undefined)
    expect(meta(history[0].citations[0]).author).to.equal(undefined)
  })

  it('withoutProvenance leaves the per-viewer fields out of what is stored', () => {
    expect(withoutProvenance({ recordId: 'r', ...PROV_OK })).to.deep.equal({ recordId: 'r' })
  })
})

/**
 * An answer its access label decides never reaches the per-record view: its shown citations get provenance in a pass
 * after the reader check. The reader check is stubbed here to decide every row by label (rows back as they came).
 */
describe('chat citations: provenance on answers the reader check decided by label', () => {
  afterEach(() => sinon.restore())

  const labelDecides = () =>
    sinon.stub(visibility, 'readerView').callsFake(async (_viewer: any, _session: any, rows: any[]) => ({ rows, verdicts: new Map() }) as any)
  const question = () => ({ _id: 'q1', messageType: 'user_query', senderId: OWNER, content: 'q' })
  const labelled = (...recordIds: string[]) => ({
    _id: 'a1', messageType: 'bot_response', senderId: OWNER, content: 'a [1]',
    citations: recordIds.map((r, i) => cite(`c${i}`, r)),
  })
  const read = async (answer: any, viewer = viewerOf(VIEWER, ORG, null)) =>
    (await redactConversationFor(appConfig, viewer, { initiator: OWNER, messages: [question(), answer] }) as any).messages[1]

  it('a label-decided answer gets provenance for the records the viewer can read, and none for the rest', async () => {
    labelDecides()
    const calls = stubAccess(['rec-ok'])
    const answer = await read(labelled('rec-ok', 'rec-no'))
    expect(calls).to.have.length(1)
    expect(calls[0]!.token.userId).to.equal(VIEWER)
    expect(calls[0]!.body.include).to.deep.equal(['provenance'])
    expect(meta(answer.citations[0]).author).to.deep.equal(PROV_OK.author)
    expect(meta(answer.citations[1]).author).to.equal(undefined)
    for (const leaked of ['Secret folder', 'Hidden Person']) expect(JSON.stringify(answer)).to.not.contain(leaked)
  })

  it('is the answer it would be with the unreadable record deleted', async () => {
    labelDecides()
    stubAccess(['rec-ok'])
    const withUnreadable = await read(labelled('rec-ok', 'rec-no'))
    sinon.restore()
    labelDecides()
    stubAccess(['rec-ok'], { 'rec-ok': PROV_OK })
    const deletedWorld = await read(labelled('rec-ok', 'rec-no'))
    expect(withUnreadable).to.deep.equal(deletedWorld)
    expect(meta(withUnreadable.citations[0]).author).to.deep.equal(PROV_OK.author)
    expect(withUnreadable.citations[1]).to.deep.equal(labelled('rec-ok', 'rec-no').citations[1])
  })

  it('a failed provenance pass leaves the answer shown, as decided', async () => {
    labelDecides()
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 503, data: {}, msg: '' } as any)
    const answer = await read(labelled('rec-ok'))
    expect(answer.answerHidden).to.equal(undefined)
    expect(answer.content).to.equal('a [1]')
    expect(meta(answer.citations[0]).author).to.equal(undefined)
  })

  it('a pass past the read deadline is not asked, and the answer stands', async () => {
    labelDecides()
    const calls = stubAccess(['rec-ok'])
    const known = newReadable()
    known.deadline = Date.now() - 1
    const out: any = await redactConversationFor(appConfig, viewerOf(VIEWER, ORG, null),
      { initiator: OWNER, messages: [question(), labelled('rec-ok')] }, { known })
    expect(calls).to.have.length(0)
    expect(out.messages[1].answerHidden).to.equal(undefined)
    expect(known.unsettled?.size ?? 0).to.equal(0)
  })

  it('a viewer whose connection limit is unknown is asked for nothing', async () => {
    labelDecides()
    const calls = stubAccess(['rec-ok'])
    const answer = await read(labelled('rec-ok'), viewerOf(VIEWER, ORG))
    expect(calls).to.have.length(0)
    expect(meta(answer.citations[0]).author).to.equal(undefined)
  })
})

/**
 * Provenance is display data: it never decides whether the reader's answers are confirmed. The access route is slow
 * only when provenance is asked; the read's deadline is short. The verdicts come back on time, the answers stay
 * shown, provenance is left out, and the slow provenance calls never open the access check's breaker.
 */
describe('chat citations: a slow provenance read never costs a verdict', () => {
  afterEach(() => sinon.restore())

  const SLOW_MS = 600
  const stubSlowProvenance = () => {
    const calls: Call[] = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      const body = this.body ? JSON.parse(this.body) : {}
      calls.push({ body, token: undefined })
      const slow = body.include?.includes('provenance')
      if (slow) await new Promise((resolve) => setTimeout(resolve, SLOW_MS))
      const asked: string[] = body.recordIds ?? []
      return {
        statusCode: 200,
        data: {
          accessible: asked.filter((r) => r !== 'rec-no'),
          accessibleUrls: [],
          unmatchedUrls: [],
          ...(slow && { provenance: { 'rec-ok': PROV_OK } }),
        },
        msg: '',
      } as any
    })
    return calls
  }
  const conversation = () => ({ initiator: OWNER, messages: [ownQuestion(), { ...ownAnswer(), citations: [cite('c1', 'rec-ok')] }] })
  const readWithin = async (ms: number) => {
    const known = newReadable()
    known.deadline = Date.now() + ms
    const started = Date.now()
    const out: any = await redactConversationFor(appConfig, viewerOf(VIEWER, ORG, null), conversation(), { known })
    return { out, took: Date.now() - started }
  }

  it('the verdict call asks for no provenance and the answer is confirmed within the deadline', async () => {
    const calls = stubSlowProvenance()
    const { out, took } = await readWithin(300)
    expect(out.messages[1].answerHidden).to.equal(undefined)
    expect(out.messages[1].content).to.equal('a [1]')
    expect(meta(out.messages[1].citations[0]).author).to.equal(undefined)
    expect(took).to.be.below(SLOW_MS)
    const verdict = calls.filter((c) => c.body.include === undefined)
    expect(verdict.length).to.be.greaterThan(0)
    // The provenance ask names when to answer by: inside what is left of the read, less the margin.
    for (const c of calls.filter((x) => x.body.include !== undefined))
      expect(c.body.answerWithinMs).to.be.within(0, 300 - 250)
  })

  it('a provenance call that never answers holds the rows 1.5 s at most, however much of the read is left', async () => {
    const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date', 'setTimeout', 'clearTimeout'] })
    try {
      const calls: any[] = []
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: any) {
        calls.push(JSON.parse(this.body))
        return new Promise<never>(() => undefined)
      })
      const known = newReadable()
      known.asked.add('i:rec-ok')
      known.ids.add('rec-ok')
      known.deadline = Date.now() + 5500
      let settled = false
      const pass: Promise<any[]> = withShownProvenance(appConfig, viewerOf(VIEWER, ORG, null), conversation().messages as any[], known)
        .finally(() => { settled = true })
      await clock.tickAsync(1500)
      expect(settled, 'the pass ended').to.equal(true)
      const shown = await pass
      expect(calls).to.have.length(1)
      expect(calls[0].include).to.deep.equal(['provenance'])
      // The query service is told to answer inside the pass's own limit, less the margin.
      expect(calls[0].answerWithinMs).to.be.within(1, 1500 - 250)
      expect(shown[1].answerHidden).to.equal(undefined)
      expect(shown[1].content).to.equal('a [1]')
      expect(meta(shown[1].citations[0]).author).to.equal(undefined)
    } finally {
      clock.restore()
    }
  })

  it('slow provenance reads never open the breaker: the next read still asks and confirms', async () => {
    stubSlowProvenance()
    for (let n = 0; n < 6; n += 1) {
      const { out } = await readWithin(300)
      expect(out.messages[1].answerHidden, `read ${n}`).to.equal(undefined)
    }
    sinon.restore()
    const calls = stubAccess(['rec-ok'])
    const { out } = await readWithin(2500)
    expect(calls.length).to.be.greaterThan(0)
    expect(out.messages[1].answerHidden).to.equal(undefined)
    expect(meta(out.messages[1].citations[0]).author).to.deep.equal(PROV_OK.author)
  })
})

/** A stored citation may carry provenance keys (a raw hit's metadata, or what another viewer was shown): they are
 * never shown to a viewer who gets no provenance for that record, and this viewer's own replace them. */
describe('chat citations: stored provenance keys are never shown as they were stored', () => {
  afterEach(() => sinon.restore())

  const storedWith = (recordId: string, extra: Record<string, unknown>) => ({
    citationId: { _id: `c-${recordId}`, content: 'x', chunkIndex: 1, metadata: { recordId, recordName: `${recordId}.pdf`, orgId: ORG, ...extra } },
  })
  const ASKER = { location: ['Asker folder'], author: { id: OWNER, name: 'Asker Person', isCurrentUser: true }, sourceCreatedAtTimestamp: 5 }
  const rows = () => [
    { _id: 'q1', messageType: 'user_query', senderId: OWNER, content: 'q' },
    { _id: 'a1', messageType: 'bot_response', senderId: OWNER, content: 'a [1]', citations: [storedWith('rec-ok', ASKER), storedWith('rec-no', ASKER)] },
  ]

  it('a citation the viewer gets no provenance for loses the stored keys; a readable one shows only the viewer\'s', async () => {
    stubAccess(['rec-ok'], { 'rec-ok': PROV_OK })
    const shown: any[] = await withShownProvenance(appConfig, viewerOf(VIEWER, ORG, null), rows())
    const [ok, no] = shown[1].citations
    expect(meta(ok)).to.include({ recordId: 'rec-ok', sourceCreatedAtTimestamp: 1000 })
    expect(meta(ok).author).to.deep.equal(PROV_OK.author)
    for (const key of ['location', 'author', 'sourceCreatedAtTimestamp']) expect(meta(no)).to.not.have.property(key)
    expect(meta(no).recordId).to.equal('rec-no')
    expect(JSON.stringify(shown)).to.not.contain('Asker')
  })

  it('a viewer asked for no provenance sees none of the stored keys either', async () => {
    const calls = stubAccess(['rec-ok'])
    const stored = rows()
    const before = JSON.parse(JSON.stringify(stored))
    const shown: any[] = await withShownProvenance(appConfig, viewerOf(VIEWER, ORG), stored)
    expect(calls).to.have.length(0)
    expect(JSON.stringify(shown)).to.not.contain('Asker')
    expect(stored).to.deep.equal(before)
  })
})
