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
import { labelContentHash } from '../../../../src/modules/enterprise_search/services/conversation/privacy/label'
import { setConversationRepository } from '../../../../src/libs/repositories/conversation'
import { answersWithoutLabels } from '../helpers/unlabelled-store'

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
    setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: finished } as never)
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

  it('removed: its row names no file, one emptied before its notes went too included', async () => {
    const notes = { notFound: { subject: 'salaries.pdf', hits: 0, line: 'I found nothing on salaries.pdf.', near: [] }, limits: { items: [], line: 'I could not open salaries.pdf.' } }
    const rows = [question, answer({ content: '', sourceRemoved: true, citations: [], ...notes, parts: [{ type: 'text', content: '', isFinal: true, ...notes }] })]
    const [, seen] = await redactMessagesFor(appConfig, viewerOf(DANA, ORG), rows, ownerOf, { known: known() })
    expect(JSON.stringify(seen)).to.not.include('salaries.pdf')
    expect(seen).to.include({ sourceRemoved: true })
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
    const DELETED = { redacted: true, reason: 'deleted' }

    it("still hides the answer from the person who asked, and says only that they can't open it", async () => {
      expect(await read(true)).to.deep.equal(LOST)
    })

    it('hides it when the source is still there and they lost access to it', async () => {
      expect(await read(false)).to.deep.equal(LOST)
    })

    it('hides it from another reader', async () => {
      expect(await read(true, CAROL)).to.deep.equal(LOST)
    })

    it('hides an answer that cites a record of it; it says deleted only when the answer itself used all that is closed', async () => {
      const cited = { content: 'Carol earns 185k [1].', citations: [cite('r-gone')] }
      expect(await read(true, DANA, answer(cited))).to.deep.equal(LOST)
      const both = answer({ ...cited, sourcesRead: { recordIds: ['kb-gone'], complete: true } })
      expect(await read(true, DANA, both)).to.deep.equal(DELETED)
      // Another reader's reason stays as it was.
      expect(await read(true, CAROL, both)).to.deep.equal(LOST)
      // Closed to the asker but still there: nothing says whether it exists.
      expect(await read(false, DANA, both)).to.deep.equal(LOST)
    })

    it('counts as a lost source for what a model is told', async () => {
      const told = await historyForModel(appConfig, viewerOf(DANA, ORG), [asked, reply], settled(true), { agentKey: undefined, ownerId: DANA })
      expect(told[1]?.content).to.equal('')
    })
  })

  describe("the asker's own answer hidden by deleted sources only", () => {
    const DELETED = { redacted: true, reason: 'deleted' }
    const LOST = { redacted: true, reason: 'no_longer_accessible' }
    const DELETED_TEXT = "You can't see this answer. A source it used was deleted."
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
      expect(out[1]?.content).to.equal(DELETED_TEXT)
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

    it('names no deletion for a file or a reference that the answer did not use itself', async () => {
      const file = { attachments: [{ recordId: 'r-gone' }] }
      const refs = { referenceData: [{ recordId: 'r-gone', name: 'Pay' }] }
      const seen = async (asked: object, over: object, k = settled()) =>
        hiddenOf((await redactMessagesFor(appConfig, viewerOf(DANA, ORG), [{ ...question, ...asked }, answer({ content: 'It says 185k.', ...over })], ownerOf, { known: k }))[1])
      const read = { sourcesRead: { recordIds: ['r-gone'], complete: true } }
      for (const [asked, over] of [[file, {}], [refs, {}], [{}, file], [{}, refs]] as const) {
        // The same whether it is missing or not accessible.
        expect(await seen(asked, over)).to.deep.equal(LOST)
        expect(await seen(asked, over, known(true)), 'closed, and still there').to.deep.equal(LOST)
        expect(await seen(asked, { ...over, ...read }), 'its run read it').to.deep.equal(DELETED)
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
        expect(seen.content).to.equal(DELETED_TEXT)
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

  describe('a source only the question names', () => {
    const LOST = { redacted: true, reason: 'no_longer_accessible' }
    // As the access check answers them: an id of another organization is one that names nothing.
    const CLOSED: Array<[string, string, boolean]> = [
      ['an id nobody has', 'r-invented', true],
      ['an id of another organization', 'r-elsewhere', true],
      ['one that is there and closed to them', 'r-closed', false],
      ['their own, deleted before the run could read it', 'r-mine', true],
    ]
    const NAMED: Array<[string, (id: string) => Record<string, unknown>]> = [
      ['attached', (id) => ({ attachments: [{ recordId: id, recordName: 'Pay' }] })],
      ['picked', (id) => ({ appliedFilters: { apps: [], kb: [], records: [{ id, name: 'Pay' }] } })],
      ['named with @', (id) => ({ appliedFilters: { apps: [], kb: [], records: [{ id, name: 'Pay', mentioned: true }] } })],
    ]
    const settled = (id: string, isGone: boolean): Readable => {
      const k = known()
      k.asked.add(`i:${id}`)
      if (isGone) k.deleted = new Set([id])
      return k
    }
    const rowsFor = async (id: string, isGone: boolean, over: Record<string, unknown>, a: Record<string, unknown> = {}) =>
      redactMessagesFor(
        appConfig,
        viewerOf(DANA, ORG),
        [
          { ...question, ...over },
          { _id: 't1', sessionId: ROOM, seq: 2, messageType: 'tool_call', content: 'Searched', requestedBy: DANA } as ViewerMessage,
          answer({ content: 'Carol earns 185k.', seq: 3, ...a }),
        ],
        ownerOf,
        { known: settled(id, isGone) },
      )

    for (const [how, naming] of NAMED)
      it(`${how}: the same rows whether it is missing or not accessible`, async () => {
        const told = await Promise.all(
          CLOSED.map(async ([, id, isGone]) => JSON.stringify(await rowsFor(id, isGone, naming(id))).split(id).join('ID')),
        )
        expect(hiddenOf(JSON.parse(told[0]!)[2])).to.deep.equal(LOST)
        for (const [n, [what]] of CLOSED.entries()) expect(told[n], what).to.equal(told[0])
      })

    it('beside a deleted source the answer used, says no more', async () => {
      for (const [what, id, isGone] of CLOSED) {
        const k = settled(id, isGone)
        k.deleted = new Set([...(k.deleted ?? []), 'r-gone'])
        const asked = { ...question, attachments: [{ recordId: id }] } as ViewerMessage
        const out = await redactMessagesFor(
          appConfig, viewerOf(DANA, ORG), [asked, answer({ content: 'x [1]', citations: [cite('r-gone')] })], ownerOf, { known: k },
        )
        expect(hiddenOf(out[1]), what).to.deep.equal(LOST)
      }
    })

    it('their own file that the run read says it was deleted once it is', async () => {
      const sourcesRead = { recordIds: ['r-mine'], complete: true }
      for (const [how, naming] of NAMED)
        expect(hiddenOf((await rowsFor('r-mine', true, naming('r-mine'), { sourcesRead }))[2]), how).to.deep.equal({
          redacted: true,
          reason: 'deleted',
        })
    })
  })

  it('a citation not marked deleted is judged as before, whatever the store says', async () => {
    const out = await view(answer({ citations: [cite('r-gone')] }))
    expect(hiddenOf(out[1])).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
    expect(finished.called).to.equal(false)
  })

  describe("the asker's own labelled answer, as the chat page reads it", () => {
    afterEach(() => resetVisibility())

    const TEXT = 'Carol earns 185k [1].'
    const VER = 'e00000000000000000000001'
    const DELETED_TEXT = "You can't see this answer. A source it used was deleted."
    const labelled = (over: Record<string, unknown> = {}) => {
      const content = typeof over.content === 'string' ? over.content : TEXT
      return answer({
        content,
        citations: [cite('r-gone')],
        labelVer: VER,
        provenance: {
          v: 5, ver: VER, contentHash: labelContentHash(content, undefined), complete: true, tagset: 1, pub: false,
          direct: { records: ['r-gone'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
          parents: [],
        },
        ...over,
      })
    }
    /** `r-gone` open to nobody: `lost` while it is there, `deleted` once it is in the trash or gone. */
    const page = async (state: 'open' | 'lost' | 'deleted', a = labelled(), closedToo: string[] = [], who = DANA) => {
      const settled = known(closedToo.includes('r-kept'))
      if (state === 'open') settled.ids.add('r-gone')
      if (state === 'deleted') settled.deleted = new Set(['r-gone'])
      const session = { _id: ROOM, orgId: ORG, userId: DANA, sharedWith: [{ userId: CAROL }] }
      const { rows } = await readerView(
        { userId: who, orgId: ORG, member: true } as never,
        session as never,
        [question, a],
        {
          member: true,
          ownerId: DANA,
          known: settled,
          perRecordFor: unlabelledAnswers,
          perRecordView: async (list, k) =>
            (await redactMessagesFor(appConfig, viewerOf(who, ORG), list as ViewerMessage[], ownerOf, { known: k })) as never,
          deps: {
            labelRule: async () => true,
            strictLabels: async () => true,
            readable: async (_who: unknown, ids: string[]) => ({
              readable: new Set(ids.filter((id) => settled.ids.has(id))),
              asked: new Set(ids),
              deleted: new Set(ids.filter((id) => settled.deleted?.has(id) === true)),
              failed: false,
              validUntil: Date.now() + 30_000,
            }),
            labels: async () => new Map([[String(a._id), a as never]]),
            runs: async () => [],
            store: { getMany: async () => new Map(), putMany: async () => undefined } as never,
          } as never,
        },
      )
      return rows[1] as Record<string, unknown>
    }

    it('is shown while they can open the record', async () => {
      const shown = await page('open')
      expect(shown.content).to.equal(TEXT)
      expect(hiddenOf(shown)).to.equal(undefined)
    })

    it('stays hidden when the record they lost is deleted later, and says only that it was deleted', async () => {
      const lost = await page('lost')
      expect(hiddenOf(lost)).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
      const deleted = await page('deleted')
      expect(hiddenOf(deleted)).to.deep.equal({ redacted: true, reason: 'deleted' })
      expect(deleted.content).to.equal(DELETED_TEXT)
      expect(JSON.stringify(deleted)).to.not.include('185k')
    })

    it('shows again once the record is back and open to them', async () => {
      await page('deleted')
      expect((await page('open')).content).to.equal(TEXT)
    })

    it('says they lost access while another source it cites is closed to them', async () => {
      const both = labelled({ citations: [cite('r-gone'), cite('r-kept')] })
      expect(hiddenOf(await page('deleted', both, ['r-kept']))).to.deep.equal({ redacted: true, reason: 'no_longer_accessible' })
    })

    it('says it was deleted when it also names the deleted record by its address', async () => {
      const cited = cite('r-gone')
      const url = 'https://wiki.example.com/pay'
      const a = labelled({
        citations: [{ ...cited, citationData: { ...cited.citationData, metadata: { recordId: 'r-gone', webUrl: url } } }],
        referenceData: [{ name: 'Pay', webUrl: url }],
      })
      const k = known()
      k.asked.add(`u:${url}`)
      k.deleted = new Set(['r-gone'])
      expect(hiddenOf((await view(a, DANA, k))[1])).to.deep.equal({ redacted: true, reason: 'deleted' })
    })

    it('one emptied with the record says it was removed, before its redaction finished and after', async () => {
      const removed = () => labelled({ content: '', citations: [cite('r-gone', true)], sourceRemoved: true })
      const finishedRow = await page('deleted', removed())
      expect(hiddenOf(finishedRow)).to.equal(undefined)
      expect(finishedRow).to.include({ content: '', sourceRemoved: true })
      finished.resolves([])
      const pending = await page('deleted', removed())
      expect(pending).to.include({ content: DELETED_TEXT, sourceRemoved: true })
    })

    it('another reader is told the same as before', async () => {
      const seen = await page('deleted', labelled(), [], CAROL)
      expect(seen.content).to.equal(DELETED_TEXT)
      expect(hiddenOf(seen)).to.deep.equal({ redacted: true, reason: 'deleted' })
    })
  })
})
