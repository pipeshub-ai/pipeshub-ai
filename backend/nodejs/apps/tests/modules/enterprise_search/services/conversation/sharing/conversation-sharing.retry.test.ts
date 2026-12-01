import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { ConversationSharing } from '../../../../../../src/modules/enterprise_search/services/conversation/sharing/conversation-sharing'
import { conversationExtensions } from '../../../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { setConversationRepository } from '../../../../../../src/libs/repositories/conversation'
import { setUserRepository } from '../../../../../../src/libs/repositories/user'
import { setNotificationRepository } from '../../../../../../src/libs/repositories/notification'

/**
 * Share changes race on a store without transactions (a single MongoDB server): each reads the chat and writes only while
 * it is still at the counter it read. A change that lost the race reads again and applies the same intent, a few times,
 * before it answers a conflict; it never writes over the other change, and it re-checks the caller's right on each read.
 */
const ORG = '6b0e00000000000000000001'
const OWNER = '6b0e00000000000000000002'
const ANN = '6b0e00000000000000000003'
const BOB = '6b0e00000000000000000004'
const CHAT_ID = '6b0e00000000000000000005'

interface Row { userId: string; accessLevel: 'read' | 'write' }

/** A chat in memory: reads hand out a copy and the counter; a write lands only at the counter it was given. */
class RacingStore {
  rev = 0
  sharedWith: Row[] = []
  isShared = false
  owner = OWNER
  writes = 0
  /** The share list after each write that landed. */
  applied: string[][] = []
  /** Every read waits here, so two changes started together both read before either writes. */
  readGate: Promise<void> = Promise.resolve()
  /** Forces every write to miss its counter. */
  alwaysConflict = false

  repo(): never {
    return {
      findGranted: async () => {
        await this.readGate
        return { _id: CHAT_ID, orgId: ORG, userId: this.owner, initiator: this.owner, isShared: this.isShared, sharedWith: this.sharedWith.map((r) => ({ ...r })), rev: this.rev, title: 't' }
      },
      setSharing: async (_scope: unknown, _id: string, patch: { isShared?: boolean; sharedWith: Row[]; expectedRev?: number }) => {
        this.writes += 1
        // A write takes a moment, so the other change reads the chat before this one lands.
        await new Promise((r) => setTimeout(r, 20))
        if (this.alwaysConflict || patch.expectedRev !== this.rev) return null
        this.rev += 1
        this.sharedWith = patch.sharedWith.map((r) => ({ userId: String(r.userId), accessLevel: r.accessLevel }))
        this.applied.push(this.sharedWith.map((r) => r.userId))
        if (patch.isShared !== undefined) this.isShared = patch.isShared
        return { _id: CHAT_ID, orgId: ORG, userId: this.owner, initiator: this.owner, isShared: this.isShared, sharedWith: this.sharedWith, rev: this.rev }
      },
    } as never
  }
}

describe('sharing a chat: a change that lost a race is applied again, then refused', () => {
  let store: RacingStore
  const grant = { session: { _id: CHAT_ID, orgId: ORG, userId: OWNER, initiator: OWNER }, role: 'owner', via: [{ type: 'owner' }], caller: { userId: OWNER, orgId: ORG } } as never
  const identity = { userId: OWNER, orgId: ORG, requestKey: {} } as never
  const sharing = () => new ConversationSharing({} as never, false)

  beforeEach(() => {
    store = new RacingStore()
    setConversationRepository(store.repo())
    setUserRepository({
      listLiveByIds: async (_org: string, ids: string[]) => ids.map((_id) => ({ _id })),
      getAny: async () => ({ _id: OWNER, fullName: 'Owner' }),
    } as never)
    setNotificationRepository({ insert: async (n: object) => ({ _id: 'n', ...n }) } as never)
    const content = conversationExtensions().content
    sinon.stub(content, 'shared').resolves()
    sinon.stub(content, 'revoke').resolves()
    sinon.stub(content, 'unshared').resolves()
  })
  afterEach(() => {
    sinon.restore()
    setConversationRepository()
    setUserRepository()
    setNotificationRepository()
  })

  /** Starts `n` changes together: each reads before any writes. */
  const together = async <T>(changes: Array<() => Promise<T>>): Promise<PromiseSettledResult<T>[]> => {
    let open!: () => void
    store.readGate = new Promise((r) => (open = r))
    const running = changes.map((c) => c())
    await new Promise((r) => setTimeout(r, 10))
    store.readGate = Promise.resolve()
    open()
    return Promise.allSettled(running)
  }

  it('two shares to different people at once both land', async () => {
    const results = await together([() => sharing().share(grant, identity, [ANN]), () => sharing().share(grant, identity, [BOB])])
    expect(results.map((r) => r.status)).to.deep.equal(['fulfilled', 'fulfilled'])
    expect(store.sharedWith.map((r) => r.userId).sort()).to.deep.equal([ANN, BOB])
    expect(store.rev).to.equal(2)
  })

  it('a share and an unshare of one person at once end as the one applied last, nothing lost', async () => {
    store.sharedWith = [{ userId: BOB, accessLevel: 'read' }]
    store.isShared = true
    const results = await together([
      () => sharing().share(grant, identity, [ANN]),
      () => sharing().unshare(grant, identity, [ANN]),
    ])
    expect(results.map((r) => r.status)).to.deep.equal(['fulfilled', 'fulfilled'])
    // Both changes landed, one after the other, each on what the other left: Bob is never dropped, and Ann's place is
    // the one the change applied last gave her.
    expect(store.applied).to.have.length(2)
    expect(store.sharedWith.map((r) => r.userId).sort()).to.deep.equal([...store.applied[1]!].sort())
    for (const list of store.applied) expect(list, 'Bob stays shared').to.include(BOB)
    const [first, last] = store.applied
    if (last!.includes(ANN)) expect(first, 'the unshare landed first').to.not.include(ANN)
    else expect(first, 'the share landed first').to.include(ANN)
    // They raced: one of them read a chat the other then changed, and wrote again.
    expect(store.writes).to.equal(3)
  })

  it('answers a conflict only once the attempts run out', async () => {
    store.alwaysConflict = true
    const [result] = await together([() => sharing().share(grant, identity, [ANN])])
    expect(result!.status).to.equal('rejected')
    expect(((result as PromiseRejectedResult).reason as { statusCode?: number }).statusCode).to.equal(409)
    expect(store.writes, 'three attempts').to.equal(3)
  })

  it('refuses, and writes nothing, when the caller no longer owns the chat on a fresh read', async () => {
    store.owner = ANN
    const [result] = await together([() => sharing().share(grant, identity, [BOB])])
    expect(result!.status).to.equal('rejected')
    expect(store.writes).to.equal(0)
  })
})
