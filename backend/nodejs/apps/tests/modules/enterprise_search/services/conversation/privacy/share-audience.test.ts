import { expect } from 'chai'
import sinon from 'sinon'
import { Logger } from '../../../../../../src/libs/services/logger.service'
import {
  configureVisibility,
  memberSinceOf,
  rememberAnswerClosures,
  resetVisibility,
  whyNotWidenable,
  widenOK,
  type ReaderSession,
  type VisibilityDeps,
  type WidenAudience,
  type WidenResult,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { memoryClosureStore } from './closure-world'
import {
  BOB,
  CAROL,
  DANA,
  FORK,
  ORG,
  PRIYA,
  R,
  R2,
  ROOM,
  T0,
  T1,
  THREAD,
  WAYS,
  ZED,
  answer,
  copyOf,
  given,
  nextId,
  refOf,
  regenerate,
  room,
  share,
  stop,
  takeOut,
  unreadShares,
  verdictOf,
  world,
  type Row,
  type World,
} from './share-world'

/**
 * A shared answer is a source whose access list is the people it was shared with. An answer built on it may be shared
 * with a target only when every share it counts on already reaches all of that target: shared with everyone in the
 * chat, every member now and later but whom it was stopped for; shared with people, those of them by their membership
 * now; a copy in the chat, everyone there but whom it was stopped for. A reader is shown what was built on it only
 * while each share it counts on still reaches them.
 */

const NOT_WIDENABLE = { ok: false, code: 'SHARE_NOT_WIDENABLE' }
const BUILT_ON_SHARED = (by: string) => ({ ok: false, code: 'SHARE_BUILT_ON_SHARED', by })

/** The check as it decides by the closures it makes, by closures kept since the writes, and by the walk: all alike. */
const widen = async (w: World, row: Row, audience: WidenAudience = 'everyone', session: ReaderSession = room): Promise<WidenResult> => {
  const ver = String(row.labelVer)
  resetVisibility()
  const made = await widenOK(row, ver, audience, { session, deps: w.deps })
  const warn = sinon.stub(Logger.prototype, 'warn')
  try {
    const walked = await widenOK(row, ver, audience, { session, deps: { ...w.deps, closures: unreadShares().closures } })
    expect(walked, 'the walk says the same').to.deep.equal(made)
  } finally {
    warn.restore()
  }
  resetVisibility()
  const closures = memoryClosureStore(w.store) as unknown as VisibilityDeps['closures']
  configureVisibility({ ...w.deps, closures })
  await rememberAnswerClosures(ORG, [...w.store.values()])
  resetVisibility()
  const kept = await widenOK(row, ver, audience, { session, deps: { ...w.deps, closures } })
  expect(kept, 'kept closures say the same').to.deep.equal(made)
  resetVisibility()
  return made
}

/** Why the share with `audience` was refused, as its asker is told (`whyNotWidenable`); it must be refused first. */
const why = async (w: World, row: Row, audience: WidenAudience = 'everyone', session: ReaderSession = room) => {
  resetVisibility()
  const widened = await widenOK(row, String(row.labelVer), audience, { session, deps: w.deps })
  expect(widened.ok, 'refused first').to.equal(false)
  resetVisibility()
  return whyNotWidenable(row, String(row.labelVer), { session, deps: w.deps, audience })
}

/** Shares the current version of `row` with `people` of the room, each by the membership they hold now. */
const withPeople = (row: Row, people: string[], more: Record<string, unknown> = {}, session: ReaderSession = room): Row => {
  share(row, { scope: 'people', ...more })
  row.consentTo = people.map((userId) => ({ userId, memberSince: memberSinceOf(session, userId) }))
  return row
}

/** The room with Priya removed and added back after the shares were made: a membership no share with people was given. */
const priyaAddedBack: ReaderSession = {
  ...room,
  sharedWith: [
    ...[CAROL, BOB].map((userId) => ({ userId, accessLevel: 'write', addedAt: T0 })),
    { userId: PRIYA, accessLevel: 'write', addedAt: new Date('2026-10-05T10:00:00Z') },
  ],
}
/** The room once Zed was added, after every share. */
const zedAdded: ReaderSession = {
  ...room,
  sharedWith: [...(room.sharedWith as unknown[]), { userId: ZED, accessLevel: 'write', addedAt: new Date('2026-10-05T10:00:00Z') }],
}

describe('an answer built on a shared answer can be shared with the people who already have it', () => {
  afterEach(() => {
    resetVisibility()
  })

  it('built on a share with everyone here: with everyone, or with any of its people by name', async () => {
    const carols = share(answer('R says the board approved it.', CAROL, { direct: { records: [R] } }))
    const bobs = answer('Bob: so it was approved.', BOB, { parents: [given(carols)] })
    const w = world([carols, bobs])
    for (const audience of ['everyone', { userIds: [PRIYA] }, { userIds: [PRIYA, DANA] }] as WidenAudience[]) {
      expect(await widen(w, bobs, audience), JSON.stringify(audience)).to.deep.equal({ ok: true, on: [refOf(carols)] })
    }
  })

  it('stopped for someone, it stands for everyone else by name, and for no share with everyone', async () => {
    const carols = share(answer('R says the board approved it.', CAROL, { direct: { records: [R] } }), { except: [PRIYA] })
    const bobs = answer('Bob: so it was approved.', BOB, { parents: [given(carols)] })
    const w = world([carols, bobs])
    expect(await widen(w, bobs)).to.deep.equal(NOT_WIDENABLE)
    expect(await widen(w, bobs, { userIds: [DANA] })).to.deep.equal({ ok: true, on: [refOf(carols)] })
    expect(await widen(w, bobs, { userIds: [PRIYA] })).to.deep.equal(NOT_WIDENABLE)
    expect(await widen(w, bobs, { userIds: [DANA, PRIYA] })).to.deep.equal(NOT_WIDENABLE)
    expect(await why(w, bobs, { userIds: [PRIYA] })).to.deep.equal(BUILT_ON_SHARED(CAROL))
  })

  it('built on a share with people: with those of them alone, never with everyone', async () => {
    const danas = withPeople(answer('R2 says the floor price.', DANA, { direct: { records: [R2] } }), [BOB, PRIYA])
    const bobs = answer('Bob: the floor price.', BOB, { parents: [given(danas)] })
    const w = world([danas, bobs])
    expect(await widen(w, bobs, { userIds: [PRIYA] })).to.deep.equal({ ok: true, on: [refOf(danas)] })
    for (const audience of ['everyone', { userIds: [CAROL] }, { userIds: [PRIYA, CAROL] }] as WidenAudience[]) {
      expect(await widen(w, bobs, audience), JSON.stringify(audience)).to.deep.equal(NOT_WIDENABLE)
      expect(await why(w, bobs, audience), JSON.stringify(audience)).to.deep.equal(BUILT_ON_SHARED(DANA))
    }
  })

  it("the earlier answer's own asker is reached by their own share: an answer built on it may go back to them", async () => {
    const danas = withPeople(answer('R2 says the floor price.', DANA, { direct: { records: [R2] } }), [BOB])
    const bobs = answer('Bob: the floor price.', BOB, { parents: [given(danas)] })
    const w = world([danas, bobs])
    for (const audience of [{ userIds: [DANA] }, { userIds: [DANA, BOB] }] as WidenAudience[]) {
      expect(await widen(w, bobs, audience), JSON.stringify(audience)).to.deep.equal({ ok: true, on: [refOf(danas)] })
    }
    // Anyone else her share doesn't name, and everyone, are still refused: she is the only one added.
    for (const audience of ['everyone', { userIds: [DANA, PRIYA] }] as WidenAudience[]) {
      expect(await widen(w, bobs, audience), JSON.stringify(audience)).to.deep.equal(NOT_WIDENABLE)
      expect(await why(w, bobs, audience), JSON.stringify(audience)).to.deep.equal(BUILT_ON_SHARED(DANA))
    }
    // Her share is for the version she gave: a new one leaves Bob's answer with nothing to count on, for her too.
    regenerate(danas, 'R2 says another price.', { records: [R2] })
    expect(await widen(w, bobs, { userIds: [DANA] })).to.deep.equal(NOT_WIDENABLE)
  })

  it('a share with people is for the membership and the version it was given', async () => {
    const danas = withPeople(answer('R2 says the floor price.', DANA, { direct: { records: [R2] } }), [BOB, PRIYA])
    const bobs = answer('Bob: the floor price.', BOB, { parents: [given(danas)] })
    const w = world([danas, bobs])
    // Priya removed and added back: the share was given to the membership she had.
    expect(await widen(w, bobs, { userIds: [PRIYA] }, priyaAddedBack)).to.deep.equal(NOT_WIDENABLE)
    expect(await why(w, bobs, { userIds: [PRIYA] }, priyaAddedBack)).to.deep.equal(BUILT_ON_SHARED(DANA))
    // Dana writes a new version: what Bob was given is shared with nobody any more.
    regenerate(danas, 'R2 says another price.', { records: [R2] })
    expect(await widen(w, bobs, { userIds: [PRIYA] })).to.deep.equal(NOT_WIDENABLE)
  })

  it('chained: a share that counts on a share with people reaches nobody the earlier one does not', async () => {
    const first = withPeople(answer('R2 says the floor price.', DANA, { direct: { records: [R2] } }), [CAROL, BOB, PRIYA])
    const second = withPeople(answer('Carol: R and the price.', CAROL, { direct: { records: [R] }, parents: [given(first)] }), [BOB, PRIYA], {
      on: [refOf(first)],
    })
    const bobs = answer('Bob: from both.', BOB, { parents: [given(second)] })
    const w = world([first, second, bobs])
    expect(await widen(w, bobs, { userIds: [PRIYA] })).to.deep.equal({ ok: true, on: [refOf(second)] })
    // Dana's share no longer names Priya: Carol's, which counts on it, stands for her no more.
    first.consentTo = (first.consentTo as Array<{ userId: string }>).filter((e) => e.userId !== PRIYA)
    expect(await widen(w, bobs, { userIds: [PRIYA] })).to.deep.equal(NOT_WIDENABLE)
    expect(await why(w, bobs, { userIds: [PRIYA] })).to.deep.equal(BUILT_ON_SHARED(CAROL))
    stop(first)
    expect(await widen(w, bobs, { userIds: [PRIYA] })).to.deep.equal(NOT_WIDENABLE)
  })

  it('a copy in this chat stands for everyone there, but whom it was stopped for', async () => {
    const original = answer('Dana, privately: R2 says the floor price.', DANA, { sessionId: THREAD, direct: { records: [R2] } })
    const copy = copyOf(original)
    const bobs = answer('Bob: the floor price.', BOB, { parents: [given(copy)] })
    const w = world([original, copy, bobs])
    expect(await widen(w, bobs)).to.deep.equal({ ok: true, on: [refOf(copy)] })
    expect(await widen(w, bobs, { userIds: [PRIYA] })).to.deep.equal({ ok: true, on: [refOf(copy)] })
    ;(copy.sharedFrom as Record<string, unknown>).notTo = [PRIYA]
    expect(await widen(w, bobs)).to.deep.equal(NOT_WIDENABLE)
    expect(await widen(w, bobs, { userIds: [PRIYA] })).to.deep.equal(NOT_WIDENABLE)
    expect(await widen(w, bobs, { userIds: [CAROL] })).to.deep.equal({ ok: true, on: [refOf(copy)] })
    expect(await why(w, bobs)).to.deep.equal(BUILT_ON_SHARED(DANA))
  })

  it("a share of another chat stands for nobody here, nor does any share outside the chat", async () => {
    const elsewhere = share(answer('R2 says the floor price.', DANA, { sessionId: FORK, direct: { records: [R2] } }))
    const bobs = answer('Bob: the floor price.', BOB, { parents: [given(elsewhere)] })
    const w = world([elsewhere, bobs])
    for (const audience of ['everyone', { userIds: [PRIYA] }] as WidenAudience[]) {
      expect(await widen(w, bobs, audience), JSON.stringify(audience)).to.deep.equal(NOT_WIDENABLE)
      expect(await why(w, bobs, audience), JSON.stringify(audience)).to.deep.equal(BUILT_ON_SHARED(DANA))
    }
    const carols = share(answer('R says the board approved it.', CAROL, { direct: { records: [R] } }))
    const onCarols = answer('Bob: so it was approved.', BOB, { parents: [given(carols)] })
    const v = world([carols, onCarols])
    for (const audience of ['outside', { outside: [PRIYA] }] as WidenAudience[]) {
      resetVisibility()
      expect(await widenOK(onCarols, String(onCarols.labelVer), audience, { session: room, deps: v.deps })).to.deep.equal(NOT_WIDENABLE)
    }
  })

  it('every other check is as it was: the reason is what the sharer can open, or a label, never a share that reaches them', async () => {
    const carols = share(answer('R says the board approved it.', CAROL, { direct: { records: [R] } }))
    // Bob's own answer from R2, which he can't open now.
    const lost = answer('R2 says.', BOB, { direct: { records: [R2] } })
    const bobs = answer('Bob: both.', BOB, { parents: [given(carols), given(lost)] })
    const w = world([carols, lost, bobs])
    for (const audience of ['everyone', { userIds: [PRIYA] }] as WidenAudience[]) {
      expect(await widen(w, bobs, audience)).to.deep.equal(NOT_WIDENABLE)
      expect(await why(w, bobs, audience)).to.deep.equal(NOT_WIDENABLE)
    }
    // A label not to be relied on, behind a share that reaches everyone: still refused, and said so.
    const partial = answer('Partly labelled.', CAROL, { complete: false })
    const shown = share(answer('Shown.', CAROL, { direct: { records: [R] }, parents: [given(partial)] }))
    const built = answer('Built.', BOB, { parents: [given(shown)] })
    const v = world([partial, shown, built])
    expect(await widen(v, built)).to.deep.equal(NOT_WIDENABLE)
    expect(await why(v, built)).to.deep.equal({ ok: false, code: 'SHARE_NOT_CHECKED' })
  })
})

describe('what each reader is shown of a shared answer built on one', () => {
  afterEach(() => {
    resetVisibility()
  })

  for (const way of WAYS) {
    describe(`judged by ${way}`, () => {
      it('shared with people on a share with people, it shows those of them it reaches, and only while that share stands', async () => {
        const danas = withPeople(answer('R2 says the floor price.', DANA, { direct: { records: [R2] } }), [BOB, PRIYA])
        // Bob's answer used his own tool too, so nobody reads it whole but him.
        const bobs = withPeople(answer('Bob: the price, by my tool.', BOB, { direct: { personal: [BOB] }, parents: [given(danas)] }), [PRIYA], {
          on: [refOf(danas)],
        })
        const w = world([danas, bobs])
        expect(await verdictOf(way, w, PRIYA, room, bobs)).to.equal('consented')
        expect(await verdictOf(way, w, CAROL, room, bobs)).to.equal('hidden')
        expect(await verdictOf(way, w, PRIYA, priyaAddedBack, bobs), 'added back').to.equal('hidden')
        stop(danas)
        expect(await verdictOf(way, w, PRIYA, room, bobs), 'Dana stopped sharing').to.equal('hidden')
      })

      it('shared with everyone on a share with everyone, people added later read it, until that share stops', async () => {
        const carols = share(answer('R says the board approved it.', CAROL, { direct: { records: [R] } }))
        const bobs = share(answer('Bob: approved, by my tool.', BOB, { direct: { personal: [BOB] }, parents: [given(carols)] }), {
          on: [refOf(carols)],
        })
        const w = world([carols, bobs])
        expect(await verdictOf(way, w, ZED, zedAdded, bobs)).to.equal('consented')
        expect(await verdictOf(way, w, PRIYA, room, bobs)).to.equal('consented')
        stop(carols)
        for (const [who, session] of [[ZED, zedAdded], [PRIYA, room]] as const) {
          expect(await verdictOf(way, w, who, session, bobs), who).to.equal('hidden')
        }
      })

      it('on a copy, it shows while the copy is in the chat, and hides once it is taken out', async () => {
        const original = answer('Dana, privately: R2 says the floor price.', DANA, { sessionId: THREAD, direct: { records: [R2] } })
        const copy = copyOf(original)
        const bobs = share(answer('Bob: the price, by my tool.', BOB, { direct: { personal: [BOB] }, parents: [given(copy)] }), {
          on: [refOf(copy)],
        })
        const w = world([original, copy, bobs])
        expect(await verdictOf(way, w, PRIYA, room, bobs)).to.equal('consented')
        takeOut(copy)
        expect(await verdictOf(way, w, PRIYA, room, bobs)).to.equal('hidden')
      })
    })
  }
})

describe('a chat with a summary shared into it, then a ticket asked for in a note', () => {
  // Dana owns the chat; Bob asks for the ticket; Priya is the third person, added later.
  afterEach(() => {
    resetVisibility()
  })

  const chat = () => {
    const summary = answer('### Conversation summary\n- Dana asked what the assistant can access.', DANA, {
      sessionId: THREAD,
      direct: { records: [R2] },
    })
    // Shared into the chat with everyone, from Dana's private thread.
    const copy = copyOf(summary)
    const note: Row = {
      _id: nextId(),
      sessionId: ROOM,
      orgId: ORG,
      seq: 1,
      messageType: 'note',
      authorUserId: BOB,
      content: 'create a ticket in the launch project named Launch checklist',
      createdAt: T1,
    }
    // Bob's answer, given the copy and his note, that used his own Jira tool.
    const ticket = answer('Created LAUNCH-12, "Launch checklist".', BOB, {
      direct: { personal: [BOB] },
      parents: [given(copy), given(note)],
    })
    return { summary, copy, note, ticket, rows: [summary, copy, note, ticket] }
  }

  it("Bob's answers can be shared with everyone in the chat, or with its people by name", async () => {
    const { copy, ticket, rows } = chat()
    const w = world(rows)
    expect(await widen(w, ticket)).to.deep.equal({ ok: true, on: [refOf(copy)] })
    // Priya gets its text: what his own tool read stays his.
    expect(await widen(w, ticket, { userIds: [PRIYA] })).to.deep.equal({ ok: true, on: [refOf(copy)], cannotOpen: [PRIYA] })
  })

  for (const way of WAYS) {
    it(`shared with everyone, people added later read it; once Dana takes the summary out, they don't (${way})`, async () => {
      const { copy, ticket, rows } = chat()
      share(ticket, { on: [refOf(copy)] })
      const w = world(rows)
      expect(await verdictOf(way, w, PRIYA, room, ticket)).to.equal('consented')
      expect(await verdictOf(way, w, ZED, zedAdded, ticket)).to.equal('consented')
      takeOut(copy)
      expect(await verdictOf(way, w, PRIYA, room, ticket)).to.equal('hidden')
      expect(await verdictOf(way, w, ZED, zedAdded, ticket)).to.equal('hidden')
    })
  }

  it('in another chat (a fork), the summary stands for nobody, so nothing built on it there can be shared', async () => {
    const { copy, rows } = chat()
    const fork: ReaderSession = { _id: FORK, orgId: ORG, userId: BOB, sharedWith: [{ userId: PRIYA, accessLevel: 'write', addedAt: T1 }] }
    const forked = answer('Bob, in the fork: from the summary.', BOB, { sessionId: FORK, parents: [given(copy)] })
    const w = world([...rows, forked])
    for (const audience of ['everyone', { userIds: [PRIYA] }] as WidenAudience[]) {
      expect(await widen(w, forked, audience, fork), JSON.stringify(audience)).to.deep.equal(NOT_WIDENABLE)
      expect(await why(w, forked, audience, fork), JSON.stringify(audience)).to.deep.equal(BUILT_ON_SHARED(DANA))
    }
  })

  it('built also on an answer Dana shared with Bob alone, his answers can be shared with nobody; with Bob and Priya, with Priya', async () => {
    const { copy, note, rows } = chat()
    const access = withPeople(answer('I can access five collections.', DANA, { direct: { records: [R2] } }), [BOB])
    const ticket = answer('Created LAUNCH-12.', BOB, { direct: { personal: [BOB] }, parents: [given(copy), given(note), given(access)] })
    const w = world([...rows, access, ticket])
    for (const audience of ['everyone', { userIds: [PRIYA] }] as WidenAudience[]) {
      expect(await widen(w, ticket, audience), JSON.stringify(audience)).to.deep.equal(NOT_WIDENABLE)
      expect(await why(w, ticket, audience), JSON.stringify(audience)).to.deep.equal(BUILT_ON_SHARED(DANA))
    }
    withPeople(access, [BOB, PRIYA])
    expect(await widen(w, ticket, { userIds: [PRIYA] })).to.deep.equal({
      ok: true,
      on: [refOf(access), refOf(copy)].sort((a, b) => (a.row < b.row ? -1 : 1)),
      cannotOpen: [PRIYA],
    })
    expect(await widen(w, ticket)).to.deep.equal(NOT_WIDENABLE)
  })
})

describe('a chat with a ticket made after a question card, then an approval card', () => {
  // Bob asks for the ticket. Each run read his own Jira; none was given a shared answer.
  afterEach(() => {
    resetVisibility()
  })

  const ticket = (parked: { complete: boolean }) => {
    const earlier = answer('Projects you can use: OPS.', BOB, { pub: true })
    // The run that asked who to assign (the question card), then the one that stopped on the approval card.
    const asked = answer('Should I assign it to you?', BOB, { direct: { personal: [BOB] }, parents: [given(earlier)] })
    const waits = answer('Waiting for your approval to run create_issue on Jira.', BOB, {
      direct: { personal: [BOB] },
      parents: [given(earlier), given(asked, 'full')],
      complete: parked.complete,
    })
    const created = answer('Created OPS-5.', BOB, {
      direct: { personal: [BOB] },
      parents: [given(earlier), given(asked, 'full'), given(waits, 'full')],
    })
    return { created, rows: [earlier, asked, waits, created] }
  }

  it("with the parked row's label complete, OPS-5's answer gets the normal share checks: shared with everyone or by name", async () => {
    const { created, rows } = ticket({ complete: true })
    const w = world(rows)
    expect(await widen(w, created)).to.deep.equal({ ok: true })
    expect(await widen(w, created, { userIds: [PRIYA] })).to.deep.equal({ ok: true, cannotOpen: [PRIYA] })
  })

  it('a parked row whose label really is incomplete still stops the share, as what could not be checked', async () => {
    const { created, rows } = ticket({ complete: false })
    const w = world(rows)
    expect(await widen(w, created)).to.deep.equal(NOT_WIDENABLE)
    expect(await why(w, created)).to.deep.equal({ ok: false, code: 'SHARE_NOT_CHECKED' })
  })
})
