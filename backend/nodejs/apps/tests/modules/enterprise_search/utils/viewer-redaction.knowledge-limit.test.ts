import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  historyForModel,
  readableRecordIds,
  redactMessagesFor,
  redactSearchesFor,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { buildAIResponseMessage } from '../../../../src/modules/enterprise_search/utils/utils'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import {
  runWithRequestContext,
  setContextIdentity,
  setContextKnowledgeLimit,
} from '../../../../src/libs/context/request-context'

/**
 * A read made with a token limited to some sources (a connected app's or a personal access token's knowledge limit)
 * is held to them: the access request of the read carries the limit, so the query service counts what lies outside
 * it as unreadable, as it does for every other read by that token.
 */

const appConfig: any = {
  aiBackend: 'http://localhost:8000',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
}
const CAROL = { userId: 'cccccccccccccccccccccccc', orgId: 'bbbbbbbbbbbbbbbbbbbbbbbb' }
const BOB = { userId: 'dddddddddddddddddddddddd', orgId: 'bbbbbbbbbbbbbbbbbbbbbbbb' }
const LIMIT = { apps: [], recordGroups: [], records: ['q'] }

const asked = () =>
  sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
    statusCode: 200,
    data: { accessible: [], accessibleUrls: [], unmatchedUrls: [], names: {}, deleted: [] },
  } as any)

const bodiesOf = (execute: sinon.SinonStub) =>
  execute.thisValues.map((command) => {
    const body = (command as unknown as { body: unknown }).body
    return typeof body === 'string' ? JSON.parse(body) : body
  })

const asCaller = <T>(limit: unknown, fn: () => Promise<T>): Promise<T> =>
  runWithRequestContext({ rootId: 'r' }, () => {
    setContextIdentity({ userId: CAROL.userId, orgId: CAROL.orgId })
    setContextKnowledgeLimit(limit)
    return fn()
  })

describe("a read held to its token's knowledge limit", () => {
  beforeEach(() => accessCheckBreakers.reset())
  afterEach(() => {
    sinon.restore()
    accessCheckBreakers.reset()
  })

  it('sends the limit with the access request of the caller’s own read', async () => {
    const execute = asked()

    await asCaller(LIMIT, () => readableRecordIds(appConfig, CAROL, ['r', 'q']))

    expect(bodiesOf(execute)).to.deep.equal([{ recordIds: ['r', 'q'], webUrls: [], knowledgeLimit: LIMIT }])
  })

  it('a check made in that request for someone else is not bound by the caller’s token', async () => {
    const execute = asked()

    await asCaller(LIMIT, () => readableRecordIds(appConfig, BOB, ['r']))

    expect(bodiesOf(execute)).to.deep.equal([{ recordIds: ['r'], webUrls: [] }])
  })

  it('a token with no limit, or no request at all, sends none', async () => {
    const execute = asked()

    await asCaller(undefined, () => readableRecordIds(appConfig, CAROL, ['r']))
    await readableRecordIds(appConfig, CAROL, ['r2'])

    expect(bodiesOf(execute)).to.deep.equal([
      { recordIds: ['r'], webUrls: [] },
      { recordIds: ['r2'], webUrls: [] },
    ])
  })

  it('a limit that names nothing reaches nothing, never everything', async () => {
    const execute = asked()

    await asCaller({}, () => readableRecordIds(appConfig, CAROL, ['r']))

    expect(bodiesOf(execute)[0]).to.deep.equal({ recordIds: ['r'], webUrls: [], knowledgeLimit: { apps: [], recordGroups: [], records: [] } })
  })
})

describe("what a token limited to some knowledge reads of its owner's past", () => {
  const readable = (...ids: string[]) =>
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      const body = typeof this.body === 'string' ? JSON.parse(this.body) : this.body
      return {
        statusCode: 200,
        data: { accessible: body.recordIds.filter((id: string) => ids.includes(id)), accessibleUrls: [], unmatchedUrls: [], names: {}, deleted: [] },
      } as any
    })
  const question = { messageType: 'user_query', content: 'What is the code word?' }
  const answer = (extra: object = {}) => ({ messageType: 'bot_response', content: 'HERON', citations: [], ...extra })
  const read = async (extra: object, limit: unknown = LIMIT) =>
    (await asCaller(limit, () => redactMessagesFor(appConfig, CAROL, [question, answer(extra)] as any[], () => CAROL.userId)))[1] as any

  beforeEach(() => accessCheckBreakers.reset())
  afterEach(() => {
    sinon.restore()
    accessCheckBreakers.reset()
  })

  it('hides an answer that names no source, from the reader and from the model', async () => {
    readable('q')
    const hidden = await read({})
    expect(hidden.answerHidden).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
    expect(hidden.content).to.not.include('HERON')

    const [, told] = await asCaller(LIMIT, () => historyForModel(appConfig, CAROL, [question, answer()] as any[], undefined, { agentKey: undefined, ownerId: CAROL.userId }))
    expect((told as any).content).to.equal('')
  })

  it('judges an answer by all its run read, not only by what it cited', async () => {
    readable('q')
    expect((await read({ sourcesRead: { recordIds: ['r'], complete: true } })).answerHidden).to.not.equal(undefined)
    expect((await read({ sourcesRead: { recordIds: ['q'], complete: true } })).content).to.equal('HERON')
  })

  it('judges an answer whose figures only rest on records by those records', async () => {
    readable('q')
    const rests = (id: string) => ({ sourcesRead: { recordIds: [id], tallied: [id], complete: true } })
    expect((await read(rests('q'))).content).to.equal('HERON')
    expect((await read(rests('r'))).answerHidden).to.not.equal(undefined)
  })

  it('leaves a session, and a token with no limit, as before', async () => {
    readable()
    expect((await read({}, null)).content).to.equal('HERON')
    // It names an open source, so what else its run read does not count.
    sinon.restore()
    readable('q')
    const cited = { citations: [{ citationData: { metadata: { recordId: 'q' } } }], sourcesRead: { recordIds: ['q', 'r'], complete: true } }
    expect((await read(cited, null)).content).to.equal('HERON')
  })

  it('judges an answer by all that the runs of the answers it was given read; a session reads it without that', async () => {
    readable('q')
    const cited = { citations: [{ citationData: { metadata: { recordId: 'q' } } }], sourcesRead: { recordIds: ['q'], complete: true } }
    const given = (over: object) => ({ ...cited, sourcesGiven: { recordIds: ['q'], complete: true, ...over } })
    expect((await read(given({}))).content).to.equal('HERON')
    for (const over of [{ read: ['r'] }, { readCut: true }, { recordIds: [], readCut: true, tooMany: true, complete: false }]) {
      const hidden = await read(given(over))
      expect(hidden.answerHidden, JSON.stringify(over)).to.not.equal(undefined)
      expect(hidden.content, JSON.stringify(over)).to.not.include('HERON')
      expect((await read(given(over), null)).content, JSON.stringify(over)).to.equal('HERON')
      // Asked for with the same limit, its run could reach nothing outside it.
      const within = { ...given(over), sourcesRead: { recordIds: ['q'], complete: true, within: LIMIT } }
      expect((await read(within)).content, JSON.stringify(over)).to.equal('HERON')
    }
  })

  it('shows an answer without a source that the same limit asked for, and no other limit reads it', async () => {
    readable('q')
    const saved = await asCaller(LIMIT, async () =>
      buildAIResponseMessage({ statusCode: 200, data: { answer: 'Hello', citations: [] } } as any),
    )
    expect(saved.sourcesRead).to.deep.equal({ recordIds: [], complete: false, within: LIMIT })
    expect((await read({ ...saved })).content).to.equal('Hello')
    expect((await read({ ...saved }, { ...LIMIT, records: ['z'] })).answerHidden).to.not.equal(undefined)
    expect(buildAIResponseMessage({ statusCode: 200, data: { answer: 'Hello', citations: [] } } as any)).to.not.have.property('sourcesRead')
  })

  it('gives the text of a past search only when it can reach all the search found', async () => {
    readable('q')
    const search = (records: Record<string, string>) => ({ userId: CAROL.userId, query: 'heron', citationIds: ['c1'], records })
    const texts = async (limit: unknown) =>
      (await asCaller(limit, () => redactSearchesFor(appConfig, CAROL, [search({ q: '{}' }), search({ q: '{}', r: '{}' }), search({})]))).map((s) => s.query)
    const [inside, partly, nothing] = await texts(LIMIT)
    expect(inside).to.equal('heron')
    expect(partly).to.not.include('heron')
    expect(nothing).to.not.include('heron')
    expect(await texts(undefined)).to.deep.equal(['heron', 'heron', 'heron'])
  })
})
