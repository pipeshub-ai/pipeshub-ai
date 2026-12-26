import { expect } from 'chai'
import sinon from 'sinon'
import {
  historyForModel,
  newReadable,
  redactMessagesFor,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import {
  readerView,
  resetVisibility,
  unlabelledAnswers,
} from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'

/**
 * A record that was deleted is no longer readable by anyone, but its redaction removed the answer that used it
 * (`sourceRemoved: true`). Once that redaction finished, the answer is judged on its other sources only, so the reader
 * is told the answer was removed instead of that they lost access. A redaction still pending still hides the answer.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb'
const DANA = 'd00000000000000000000001'
const CAROL = 'c00000000000000000000002'
const appConfig: any = undefined

/** The access service's answers, settled: the deleted record is unreadable, the kept one readable unless `lostKept`. */
const known = (lostKept = false): Readable => {
  const k = newReadable()
  for (const id of ['r-gone', 'r-kept']) k.asked.add(`i:${id}`)
  if (!lostKept) k.ids.add('r-kept')
  return k
}
const MARKER: Record<string, number> = { 'r-gone': 1, 'r-kept': 2 }
const cite = (recordId: string, recordDeleted = false) => ({
  citationId: `c-${recordId}`,
  citationData: {
    _id: `c-${recordId}`,
    chunkIndex: MARKER[recordId],
    metadata: { recordId, ...(recordDeleted && { recordDeleted: true }) },
  },
})
const question: ViewerMessage & Record<string, unknown> = {
  _id: 'q1', sessionId: ROOM, seq: 1, messageType: 'user_query', content: 'What does Carol earn?', authorUserId: DANA,
}
const answer = (over: Record<string, unknown>): ViewerMessage & Record<string, unknown> => ({
  _id: 'a2', sessionId: ROOM, seq: 2, messageType: 'bot_response', content: '', requestedBy: DANA, citations: [], ...over,
})
const ownerOf = (m: ViewerMessage): string | undefined =>
  (m as { authorUserId?: string }).authorUserId ?? (m as { requestedBy?: string }).requestedBy
const hiddenOf = (m: object | undefined) => (m as { answerHidden?: unknown } | undefined)?.answerHidden

describe('an answer whose source was deleted and redacted is not hidden as lost access', () => {
  let finished: sinon.SinonStub
  beforeEach(() => {
    finished = sinon.stub().resolves(['r-gone'])
    setConversationRepository({ listRedactedRecordIds: finished } as never)
  })
  afterEach(() => {
    setConversationRepository()
    sinon.restore()
  })

  const view = (a: ViewerMessage, who = DANA, k = known()) =>
    redactMessagesFor(appConfig, viewerOf(who, ORG), [question, a], ownerOf, { known: k })

  it('removed: an answer that used only the deleted record is shown with its source-removed flag', async () => {
    const out = await view(answer({ citations: [cite('r-gone', true)], sourceRemoved: true }))
    expect(hiddenOf(out[1])).to.equal(undefined)
    expect(out[1]).to.deep.include({ sourceRemoved: true })
    expect(finished.calledOnceWith(ORG, ['r-gone'], { finished: true })).to.equal(true)
  })

  it("removed: a kept source the reader can't open still hides it, as any answer that used it", async () => {
    const out = await view(answer({ citations: [cite('r-gone', true), cite('r-kept')], sourceRemoved: true }), DANA, known(true))
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
  })

  it('an old object flag is not the removal mark: the deleted citation still hides the answer', async () => {
    const out = await view(answer({ citations: [cite('r-gone', true)], sourceRemoved: { scope: 'whole' } }))
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
  })

  it('a record read, not cited, by another person\'s answer counts once its redaction finished', async () => {
    const out = await view(
      answer({ sourcesRead: { recordIds: ['r-gone'], complete: true }, sourceRemoved: true }),
      CAROL,
    )
    expect(hiddenOf(out[1])).to.equal(undefined)
  })

  it('pending: a redaction not yet finished still hides the answer', async () => {
    finished.resolves([])
    const out = await view(answer({ citations: [cite('r-gone', true)], sourceRemoved: true }))
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
  })

  it('another row that still cites the record, unredacted, stays hidden though one row in the same read was redacted', async () => {
    const redacted = answer({ citations: [cite('r-gone', true)], sourceRemoved: true })
    const later = { ...answer({ content: 'Carol earns 185k [1].', citations: [cite('r-gone')] }), _id: 'a4', seq: 4 }
    const out = await redactMessagesFor(
      appConfig,
      viewerOf(DANA, ORG),
      [question, redacted, { ...question, _id: 'q3', seq: 3 }, later],
      ownerOf,
      { known: known() },
    )
    expect(hiddenOf(out[1])).to.equal(undefined)
    expect(hiddenOf(out[3])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
  })

  it("a read record on a row without sourceRemoved is judged as before, though another row's citation qualified it", async () => {
    const redacted = answer({ citations: [cite('r-gone', true)], sourceRemoved: true })
    const later = {
      ...answer({ content: 'Carol earns 185k.', sourcesRead: { recordIds: ['r-gone'], complete: true } }),
      _id: 'a4',
      seq: 4,
    }
    const out = await redactMessagesFor(
      appConfig,
      viewerOf(CAROL, ORG),
      [question, redacted, { ...question, _id: 'q3', seq: 3 }, later],
      ownerOf,
      { known: known() },
    )
    expect(hiddenOf(out[3])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
  })

  it('a row read before its redaction rewrote it stays hidden though its citation already reads as deleted', async () => {
    // The row as loaded still holds the record's sentence and no removal flag; its citation was resolved after.
    const out = await view(answer({ content: 'Carol earns 185k [1].', citations: [cite('r-gone', true)] }))
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
  })

  describe('a source the question was narrowed to, deleted since', () => {
    const asked = { ...question, appliedFilters: { apps: [{ id: 'kb-gone', name: 'Old handbook', nodeType: 'app' }], kb: [] } }
    const reply = answer({ content: '2 plus 2 is 4.' })
    const settled = (deleted: boolean): Readable => {
      const k = known()
      k.asked.add('i:kb-gone')
      if (deleted) k.deleted = new Set(['kb-gone', 'r-gone'])
      return k
    }
    const read = async (deleted: boolean, who = DANA, a = reply) =>
      hiddenOf((await redactMessagesFor(appConfig, viewerOf(who, ORG), [asked, a], ownerOf, { known: settled(deleted) }))[1])
    const LOST = { redacted: true, reason: 'no_longer_accessible' }

    it('does not hide the answer from the person who asked', async () => {
      expect(await read(true)).to.equal(undefined)
    })

    it('hides it when the source is still there and they lost access to it', async () => {
      expect(await read(false)).to.deep.equal(LOST)
    })

    it('hides it from another reader', async () => {
      expect(await read(true, CAROL)).to.deep.equal(LOST)
    })

    it('hides an answer that cites a record of it, and tells only the person who asked that it was deleted', async () => {
      const cited = answer({ content: 'Carol earns 185k [1].', citations: [cite('r-gone')], attachments: [{ recordId: 'r-gone', recordName: 'Pay.pdf' }] })
      const out = await redactMessagesFor(appConfig, viewerOf(DANA, ORG), [asked, cited], ownerOf, { known: settled(true) })
      expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'deleted' })
      expect(out[1]?.citations).to.deep.equal([])
      expect(JSON.stringify(out[1])).to.not.match(/185k|r-gone|Pay\.pdf/)
      // Another reader's reason stays as it was.
      expect(await read(true, CAROL, cited)).to.deep.equal(LOST)
      // Closed to the asker but still there: nothing says whether it exists.
      expect(await read(false, DANA, cited)).to.deep.equal(LOST)
    })

    it('counts as a lost source for what a model is told', async () => {
      const told = await historyForModel(appConfig, viewerOf(DANA, ORG), [asked, reply], settled(true))
      expect(told[1]?.content).to.equal('')
    })
  })

  describe("the asker's own answer hidden by deleted sources only", () => {
    const DELETED = { redacted: true, reason: 'deleted' }
    const LOST = { redacted: true, reason: 'no_longer_accessible' }
    const settled = (over: (k: Readable) => void = () => undefined): Readable => {
      const k = known(true)
      k.deleted = new Set(['r-gone'])
      over(k)
      return k
    }
    const said = (...ids: string[]) => answer({ content: 'Carol earns 185k [1].', citations: ids.map((id) => cite(id)) })

    it('says a source was deleted, and keeps nothing of what it said', async () => {
      const out = await view(said('r-gone'), DANA, settled())
      expect(hiddenOf(out[1])).to.deep.equal(DELETED)
      expect(out[1]?.content).to.match(/was deleted since\. Ask again/)
      expect(out[1]?.citations).to.deep.equal([])
      expect(JSON.stringify(out[1])).to.not.include('185k')
    })

    it('says access was lost once one closed source is still there', async () => {
      expect(hiddenOf((await view(said('r-gone', 'r-kept'), DANA, settled()))[1])).to.deep.equal(LOST)
    })

    it('says as before while rows of its turn could not be read', async () => {
      const seen = async (opts: object, a = said('r-gone')) =>
        hiddenOf((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), [question, a], ownerOf, { known: settled(), ...opts }))[1])
      expect(await seen({ trailUnknown: true })).to.deep.equal(LOST)
      expect(await seen({ leadUnknown: true }), 'another turn').to.deep.equal(DELETED)
      const [tail] = await redactMessagesFor(appConfig, viewerOf(DANA, ORG), [said('r-gone')], ownerOf, { known: settled(), leadUnknown: true })
      expect(hiddenOf(tail)).to.deep.equal(LOST)
    })

    it('says as before while another source could not be checked', async () => {
      const k = settled((r) => r.asked.delete('i:r-kept'))
      expect(hiddenOf((await view(said('r-gone', 'r-kept'), DANA, k))[1])).to.deep.equal(LOST)
    })

    it('keeps the file behind it hidden too, and says nothing of whether a closed source exists', async () => {
      const filed = { ...said('r-gone'), attachments: [{ recordId: 'r-gone', recordName: 'Pay.pdf' }] }
      const out = await view(filed, DANA, settled())
      expect(hiddenOf(out[1])).to.deep.equal(DELETED)
      expect(JSON.stringify(out[1])).to.not.match(/185k|r-gone|Pay\.pdf/)
      // Closed to the asker and still there.
      expect(hiddenOf((await view(filed, DANA, known(true)))[1])).to.deep.equal(LOST)
      expect(hiddenOf((await view(filed, CAROL, settled()))[1])).to.deep.equal(LOST)
    })

    it('does not name a deletion for a source that may never have been open to the asker', async () => {
      const only = (over: Record<string, unknown>) => view(answer({ content: 'Carol earns 185k.', ...over }), DANA, settled())
      const read = { recordIds: ['r-gone'], complete: true }
      // Read as the asker: they could open it then.
      expect(hiddenOf((await only({ sourcesRead: read }))[1])).to.deep.equal(DELETED)
      // Only an earlier answer the run was given, or something it was told, used it.
      const given = { sources: [], recordIds: ['r-gone'], complete: true }
      expect(hiddenOf((await only({ sourcesRead: { ...read, told: ['r-gone'] } }))[1])).to.deep.equal(LOST)
      expect(hiddenOf((await only({ sourcesRead: { recordIds: [], complete: true }, sourcesGiven: given }))[1])).to.not.deep.equal(DELETED)
    })

    it('says so of a file they brought, and of what the answer or their question referred to', async () => {
      const file = { attachments: [{ recordId: 'r-gone' }] }
      const refs = { referenceData: [{ recordId: 'r-gone', name: 'Pay' }] }
      const seen = async (asked: object, over: object, k = settled()) =>
        hiddenOf((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), [{ ...question, ...asked }, answer({ content: 'It says 185k.', ...over })], ownerOf, { known: k }))[1])
      for (const [asked, over] of [[file, {}], [refs, {}], [{}, file], [{}, refs]] as const) {
        expect(await seen(asked, over)).to.deep.equal(DELETED)
        expect(await seen(asked, over, known(true)), 'closed, and still there').to.deep.equal(LOST)
      }
      // Another person's question brought it.
      expect(await seen({ ...file, authorUserId: CAROL }, {})).to.deep.equal(LOST)
      // A copied question that names nobody does not say who brought it.
      expect(await seen({ ...file, copied: true, authorUserId: undefined }, {})).to.deep.equal(LOST)
      // Only the service agent its run read as could open it.
      expect(await seen({}, { ...refs, sourcesRead: { recordIds: ['r-kept'], complete: true, asAgent: true } })).to.not.deep.equal(DELETED)
    })

    it("does not take the chat owner's question that names nobody for a co-writer's own", async () => {
      const brought = { ...question, _id: 'q0', seq: 0, authorUserId: undefined, attachments: [{ recordId: 'r-gone' }] }
      const theirs = answer({ content: 'It says 185k.', sourcesRead: { recordIds: ['r-gone'], complete: true, told: ['r-gone'] } })
      const seen = async (owner: string) =>
        hiddenOf((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), [brought, question, theirs], (m) => ownerOf(m) ?? owner, { known: settled() }))[2])
      expect(await seen(CAROL)).to.deep.equal(LOST)
      expect(await seen(DANA), 'their own chat').to.deep.equal(DELETED)
    })

    it('tells another reader as before', async () => {
      expect(hiddenOf((await view(said('r-gone'), CAROL, settled()))[1])).to.deep.equal(LOST)
    })

    describe('as the page of a shared chat gives it', () => {
      afterEach(() => resetVisibility())

      const page = async (who: string, known: Readable) => {
        // It holds no label, so the per-record view decides it for every member.
        const row = said('r-gone')
        const { rows } = await readerView(
          { userId: who, orgId: ORG, member: true } as never,
          { _id: ROOM, orgId: ORG, userId: DANA, sharedWith: [{ userId: CAROL }] } as never,
          [question, row],
          {
            member: true,
            ownerId: DANA,
            known,
            perRecordFor: unlabelledAnswers,
            perRecordView: async (list, k) =>
              (await redactMessagesFor(appConfig, viewerOf(who, ORG), list as ViewerMessage[], ownerOf, { known: k })) as never,
            deps: {
              labelRule: async () => true,
              strictLabels: async () => true,
              switchAt: async () => undefined,
              readable: async (_who: unknown, ids: string[]) => ({
                readable: new Set<string>(),
                asked: new Set(ids),
                deleted: new Set(ids.filter((id) => known.deleted?.has(id) === true)),
                failed: false,
                validUntil: Date.now() + 30_000,
              }),
              labels: async () => new Map([[String(row._id), row as never]]),
              runs: async () => [],
              store: { getMany: async () => new Map(), putMany: async () => undefined } as never,
            } as never,
          },
        )
        return rows[1] as Record<string, unknown>
      }

      it('the person who asked is told of the deletion, and nothing of what it said', async () => {
        const seen = await page(DANA, settled())
        expect(hiddenOf(seen)).to.deep.equal(DELETED)
        expect(seen.content).to.match(/was deleted since\. Ask again/)
        expect(JSON.stringify(seen)).to.not.match(/185k|r-gone/)
      })

      it('another reader is told they lost access, whether it was deleted or only closed to them', async () => {
        const seen = await page(CAROL, settled())
        expect(hiddenOf(seen)).to.deep.equal(LOST)
        expect(JSON.stringify(seen)).to.not.match(/deleted|185k|r-gone/)
        expect(await page(CAROL, known(true))).to.deep.equal(seen)
      })
    })
  })

  it('a citation not marked deleted is judged as before, whatever the store says', async () => {
    const out = await view(answer({ citations: [cite('r-gone')] }))
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
    expect(finished.called).to.equal(false)
  })
})
