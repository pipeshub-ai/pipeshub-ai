import { expect } from 'chai'
import { Types } from 'mongoose'
import { includableRows, readerView, resetVisibility } from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { answersOnlyTurns, givesEarlierResults } from '../../../../../../src/modules/enterprise_search/utils/earlier-turns'
import { ANSWER_UNCONFIRMED, type Readable } from '../../../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { stampTurnRow } from '../../../../../../src/modules/enterprise_search/services/conversation/turn/turn-run'
import type { IMessage } from '../../../../../../src/modules/enterprise_search/types/conversation.interfaces'
import { CAROL, DANA, ORG, ROOM, T1, answer, nextId, room, world, type Row } from './share-world'

/**
 * What a turn is given of what earlier turns' tools returned, and the answers given it, in a build whose answers carry no
 * label. A turn run while nobody else read the chat is given the earlier tool results and reference data; nothing names
 * the records those came from, so the rows it writes are marked. Another person's marked answer then reaches neither a
 * reader nor someone else's later run, and every answer after it goes the same way, as the reader's view hides it.
 */

const SEARCH = { tool_name: 'search', result: 'Alpha budget 4.2M' }
const ASK = { tool_name: 'internaltools__ask_user_question', result: '{"answers":["EU"]}' }

describe('the earlier tool results a turn is given', () => {
  it('are what tools returned and the reference data they found, never the cards the person answered', () => {
    expect(givesEarlierResults([{ role: 'bot_response', content: 'a', tool_results: [SEARCH] }])).to.equal(true)
    expect(givesEarlierResults([{ role: 'bot_response', content: 'a', referenceData: [{ name: 'Alpha plan', id: 'a1' }] }])).to.equal(true)
    expect(givesEarlierResults([{ role: 'bot_response', content: 'a', tool_results: [ASK] }])).to.equal(false)
    expect(givesEarlierResults([{ role: 'bot_response', content: 'a', referenceData: [] }])).to.equal(false)
    expect(givesEarlierResults([])).to.equal(false)
  })

  it('are none of the turns a chat others read gives', () => {
    const turns = [
      { role: 'user_query', content: 'what do our plans say?' },
      { role: 'bot_response', content: 'Charlie lists three themes.', tool_results: [SEARCH, ASK], referenceData: [{ name: 'Alpha plan' }] },
    ]
    expect(givesEarlierResults(answersOnlyTurns(turns))).to.equal(false)
  })

  it('mark every row the turn given them writes, and no row of any other turn', () => {
    const row = { messageType: 'bot_response', content: 'It is 4.2M.' } as unknown as IMessage
    const asker = new Types.ObjectId().toString()
    expect(stampTurnRow(row, { requestedBy: asker, earlierResults: true })).to.include({ earlierResults: true, requestedBy: asker })
    expect(stampTurnRow(row, { requestedBy: asker })).to.not.have.property('earlierResults')
  })
})

describe("someone else's later run, in a build whose answers carry no label", () => {
  beforeEach(() => resetVisibility())
  afterEach(() => resetVisibility())

  const question = (content: string, by: string): Row => ({
    _id: nextId(),
    sessionId: ROOM,
    orgId: ORG,
    messageType: 'user_query',
    content,
    requestedBy: by,
    createdAt: T1,
  })
  /** An answer of Dana's as this build stores it: no label. */
  const unlabelled = (content: string, more: Record<string, unknown> = {}): Row => answer(content, DANA, { provenance: undefined, ...more })

  /** Dana's turns: the first searched; the second was written from that search; the third followed it. */
  const chat = (): Row[] => [
    question('What do our plans say?', DANA),
    unlabelled('The public Charlie plan lists three themes.'),
    question('And the Alpha one?', DANA),
    unlabelled('Alpha budget 4.2M.', { earlierResults: true }),
    question('Thanks. Anything else?', DANA),
    unlabelled('That is all I found.'),
  ]

  /** The row as one stored before the mark was recorded. */
  const unmarked = (row: Row): Row => {
    const old = { ...row }
    delete old.earlierResults
    return old
  }

  const historyFor = async (who: string, rows: Row[]): Promise<string[]> => {
    const w = world(rows)
    const sent = await includableRows({ userId: who, orgId: ORG, member: true }, room, rows, {
      deps: { ...w.deps, labelRule: async () => false },
      member: true,
    })
    return sent.filter((r) => (r as Row).messageType === 'bot_response').map((r) => String((r as Row).content))
  }

  it("is given none of an answer Dana's run wrote from what earlier tools returned, and none of what follows it", async () => {
    expect(await historyFor(CAROL, chat())).to.deep.equal(['The public Charlie plan lists three themes.', '', ''])
  })

  it('is given one that keeps a whole list of what those tools read, and what follows it; any less than that and it is not', async () => {
    const whole = { recordIds: ['rec-1'], complete: true }
    const withList = (sourcesGiven: unknown): Row[] => chat().map((row) => (row.earlierResults === true ? { ...row, sourcesGiven } : row))
    expect(await historyFor(CAROL, withList(whole))).to.deep.equal(['The public Charlie plan lists three themes.', 'Alpha budget 4.2M.', 'That is all I found.'])
    for (const less of [null, {}, { ...whole, complete: false }, { ...whole, readCut: true }, { recordIds: [], readCut: true, tooMany: true, complete: false }])
      expect(await historyFor(CAROL, withList(less)), JSON.stringify(less)).to.deep.equal(['The public Charlie plan lists three themes.', '', ''])
  })

  const whole = { recordIds: ['rec-1'], complete: true }
  const LABEL = { complete: true, sources: [] }
  /** Rows whose lists are whole, and that a memory reached: said on either list, or by the label itself. */
  const reached: Array<[string, Record<string, unknown>]> = [
    ['its run was given one', { sourcesGiven: whole, sourcesRead: { ...whole, memories: true } }],
    ['the run of an answer it was given was', { sourcesGiven: { ...whole, memories: true }, sourcesRead: whole }],
    ['its label, read with it, cannot be read', { sourcesGiven: whole, sourcesRead: whole, label: {} }],
    ['its label, read with it, names one', { sourcesGiven: whole, sourcesRead: whole, label: { ...LABEL, memories: ['m-1'] } }],
  ]
  const marked = (more: Record<string, unknown>): Row[] => chat().map((row) => (row.earlierResults === true ? { ...row, ...more } : row))

  for (const [why, more] of reached) {
    it(`is given none of one with whole lists that a memory reached, nor of what follows it: ${why}`, async () => {
      expect(await historyFor(CAROL, marked(more))).to.deep.equal(['The public Charlie plan lists three themes.', '', ''])
      expect(await historyFor(DANA, marked(more)), 'her own').to.deep.equal(['The public Charlie plan lists three themes.', 'Alpha budget 4.2M.', 'That is all I found.'])
    })
  }

  it('is given one no memory reached, whether its label is whole or not', async () => {
    for (const complete of [true, false])
      expect(await historyFor(CAROL, marked({ sourcesGiven: whole, sourcesRead: whole, label: { ...LABEL, complete } }))).to.include('Alpha budget 4.2M.')
  })

  it("the reader's view hides them the same way, in the same words as any other", async () => {
    for (const [why, more] of reached) {
      const rows = marked(more)
      const read = async (who: string) => {
        const { rows: shown } = await readerView({ userId: who, orgId: ORG, member: true }, room, rows, {
          deps: { ...world(rows).deps, labelRule: async () => false, rowsUpTo: async () => [] },
          member: true,
          perRecordView: async <M extends object>(asked: M[]): Promise<M[]> => asked,
        })
        return (shown as Row[]).filter((r) => r.messageType === 'bot_response')
      }
      const carols = await read(CAROL)
      expect(carols.map((r) => (r.answerHidden as { reason?: string } | undefined)?.reason), why).to.deep.equal([undefined, 'sources_not_known', 'no_access'])
      expect(JSON.stringify(carols), why).to.not.include('4.2M')
      expect((await read(DANA)).map((r) => r.answerHidden), why).to.deep.equal([undefined, undefined, undefined])
    }
  })

  it('her own next run is given them all', async () => {
    expect(await historyFor(DANA, chat())).to.deep.equal([
      'The public Charlie plan lists three themes.',
      'Alpha budget 4.2M.',
      'That is all I found.',
    ])
  })

  it('is given nothing of what follows an answer its own filter emptied, which went to every later run as history', async () => {
    const rows = chat().map(unmarked)
    // The history filter emptied Dana's first answer for Carol: it used a record she can't open.
    rows[1] = { ...rows[1], content: '', answerHidden: { redacted: true, reason: 'no_longer_accessible' } } as Row
    expect(await historyFor(CAROL, rows)).to.deep.equal(['', '', ''])
  })

  it("is given Dana's answer as text, without its steps, tools, sources and files; her own next run is given it whole", async () => {
    const steps = {
      parts: [{ type: 'tool', toolName: 'search', input: { query: 'Alpha' }, output: SEARCH.result }],
      tools: [SEARCH],
      reasoning: [{ text: 'Alpha first' }],
      referenceData: [{ name: 'Alpha plan', id: 'a1' }],
      attachments: [{ recordId: 'a1', recordName: 'Alpha.pdf' }],
    }
    const rows = [question('What do our plans say?', DANA), unlabelled('Three themes.', steps)]
    const sentTo = async (who: string): Promise<Row> =>
      (
        await includableRows({ userId: who, orgId: ORG, member: true }, room, rows, {
          deps: { ...world(rows).deps, labelRule: async () => false },
          member: true,
        })
      )[1] as Row
    const others = await sentTo(CAROL)
    expect(others).to.include({ content: 'Three themes.' })
    for (const field of Object.keys(steps)) expect(others[field], field).to.deep.equal([])
    expect(await sentTo(DANA)).to.deep.include({ content: 'Three themes.', ...steps })
  })

  it('an answer stored before the mark was recorded goes as before, by what its own filter left of it', async () => {
    const old = chat().map(unmarked)
    expect(await historyFor(CAROL, old)).to.deep.equal([
      'The public Charlie plan lists three themes.',
      'Alpha budget 4.2M.',
      'That is all I found.',
    ])
  })
})

describe('an answer whose sources are not all known, in a build whose answers carry no label', () => {
  beforeEach(() => resetVisibility())
  afterEach(() => resetVisibility())

  /** What Carol is told of each answer; the view leaves every one unknown, after a check that answered or one that `failed`. */
  const reasons = async (rows: Row[], failed: boolean): Promise<unknown[]> => {
    const w = world(rows)
    const { rows: shown } = await readerView({ userId: CAROL, orgId: ORG, member: true }, room, rows, {
      deps: { ...w.deps, labelRule: async () => false },
      member: true,
      perRecordView: async <M extends object>(asked: M[], known: Readable): Promise<M[]> => {
        if (failed) known.unsettled = new Set(['i:rec-1'])
        return asked.map((row) => ({ ...row, content: '', answerHidden: { ...ANSWER_UNCONFIRMED } }))
      },
    })
    return shown.map((row) => ((row as Row).answerHidden as { reason?: string } | undefined)?.reason)
  }
  const danas = (content: string, more: Record<string, unknown> = {}): Row => answer(content, DANA, { provenance: undefined, ...more })
  const chat = (): Row[] => [danas('Themes.'), danas('4.2M.', { earlierResults: true }), danas('Nothing else.')]

  it('says its sources are not known once it was given earlier tool results; what follows it says no access: trying again changes neither', async () => {
    expect(await reasons(chat(), false)).to.deep.equal([ANSWER_UNCONFIRMED.reason, 'sources_not_known', 'no_access'])
  })

  it('says to try again while the check gives no answer, whatever it was given', async () => {
    const again = ANSWER_UNCONFIRMED.reason
    expect(await reasons(chat(), true)).to.deep.equal([again, again, again])
  })
})

describe("someone else's answer to a card, in a build whose answers carry no label", () => {
  beforeEach(() => resetVisibility())
  afterEach(() => resetVisibility())

  const picks = (): Row[] => [
    { _id: nextId(), sessionId: ROOM, orgId: ORG, messageType: 'user_query', content: 'Plan the launch', requestedBy: DANA, createdAt: T1 },
    answer('Which region?', DANA, { provenance: undefined }),
    { _id: nextId(), sessionId: ROOM, orgId: ORG, messageType: 'user_query', content: 'User selections:\nWhich region? -> EU private pilot', answersCard: nextId(), requestedBy: DANA, createdAt: T1 },
  ]

  const questionsFor = async (who: string): Promise<string[]> => {
    const rows = picks()
    const w = world(rows)
    const sent = await includableRows({ userId: who, orgId: ORG, member: true }, room, rows, {
      deps: { ...w.deps, labelRule: async () => false },
      member: true,
    })
    return sent.filter((r) => (r as Row).messageType === 'user_query').map((r) => String((r as Row).content))
  }

  it("reaches another person's later run only as answered, never with the picks", async () => {
    const sent = await questionsFor(CAROL)
    expect(sent.join('\n')).to.not.include('EU private pilot')
    expect(sent[1]).to.equal('Answered a question from the assistant.')
  })

  it("reaches its author's own run whole", async () => {
    expect((await questionsFor(DANA))[1]).to.include('EU private pilot')
  })
})
