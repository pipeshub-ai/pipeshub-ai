import { expect } from 'chai'
import sinon from 'sinon'
import { MongoClient } from 'mongodb'
import {
  ACTIVE_FENCE_TRUST_MS, APP_MONGO_DEFAULT_OPTIONS, DRIVER_MAX_BACKOFF_MS, FENCE_COLLECTION, FENCE_WAIT_QUEUE_MS, fenceClientOptions, fenceCutoverWaitMs, fenceSendMs, setFenceTrustMsForTests, FENCED_WRITE_COMMENT, FENCE_VISIBLE_MS, isFencedWriteComment, FENCE_READ_DEADLINE_MS, WRITE_TIMEOUT_MS, assertMongoWritable, forgetFenceCache, installMongoFence,
} from '../../../src/libs/repositories/fence'
import { DocStoreFencedError, DocStoreReadOnlyError } from '../../../src/libs/repositories/errors'
import { ServiceUnavailableError } from '../../../src/libs/errors/http.errors'
import { envGuard } from '../../helpers/env-guard'

type Fence = { mode?: string } | null | Error | 'stalled'

/** A stand-in for the driver's Collection: records what reaches the "server". */
const signals: AbortSignal[] = []
const readSignals: AbortSignal[] = []
function makeCollectionClass(state: { fence: Fence; log: unknown[][] }) {
  class Col {
    s = {
      db: {
        collection: (name: string) => ({
          findOne: async (filter: object, options: { signal: AbortSignal }) => {
            const { signal } = options
            readSignals.push(signal)
            state.log.push(['fence-read', name, filter, { ...options, signal: 'deadline' }])
            if (state.fence instanceof Error) throw state.fence
            // as the driver does: a read that gets no answer settles only when its signal aborts
            if (state.fence === 'stalled') return new Promise<never>((_, reject) => { signal.addEventListener('abort', () => { reject(signal.reason as Error) }) })
            return state.fence
          },
        }),
      },
    }
    constructor(readonly collectionName: string) {}
    async findOne() { return 'read' }
  }
  const proto = Col.prototype as unknown as Record<string, unknown>
  for (const m of ['insertOne', 'insertMany', 'bulkWrite', 'updateOne', 'updateMany', 'replaceOne', 'deleteOne', 'deleteMany', 'findOneAndDelete', 'findOneAndReplace', 'findOneAndUpdate', 'drop', 'rename'])
    proto[m] = async (...args: unknown[]) => { state.log.push([m, ...args.map((a) => { const s = (a as { signal?: unknown } | undefined)?.signal; if (!(s instanceof AbortSignal)) return a; signals.push(s); return { ...(a as object), signal: 'deadline' } })]); return 'ok' }
  return Col as typeof Col & { prototype: { insertOne(d: object, o?: object): Promise<string>; updateOne(f: object, u: object, o?: object): Promise<string>; deleteMany(f?: object, o?: object): Promise<string> } }
}

describe('Mongo store fence', () => {
  // The tests here, and the code they run, change process.env: the file leaves it as it found it.
  const fileEnv = envGuard()
  before(() => fileEnv.snapshot())
  beforeEach(() => forgetFenceCache());
  // the tests below read the fence on every write; the trust window has its own test
  before(() => { process.env.DOC_STORE_FENCE = 'on'; setFenceTrustMsForTests(0) })
  after(() => { process.env.DOC_STORE_FENCE = 'off'; setFenceTrustMsForTests(ACTIVE_FENCE_TRUST_MS) })

  // installMongoFence wraps once per process; each test gets its own class, so reset the module flag by re-requiring
  const fresh = () => {
    delete require.cache[require.resolve('../../../src/libs/repositories/fence')]
    return require('../../../src/libs/repositories/fence') as typeof import('../../../src/libs/repositories/fence')
  }
  const setup = (fence: Fence) => {
    const state = { fence, log: [] as unknown[][] }
    const Col = makeCollectionClass(state)
    const f = fresh()
    f.setFenceTrustMsForTests(0)
    f.installMongoFence(Col)
    return { state, c: new Col('things') }
  }

  it('reads the fence from the primary with a 2 s deadline, then (while moving) writes with maxTimeMS 5000', async () => {
    const { state, c } = setup({ mode: 'draining' })
    await c.insertOne({ a: 1 })
    expect(state.log[0]).to.deep.equal(['fence-read', FENCE_COLLECTION, { _id: 'fence' }, { readPreference: 'primary', maxTimeMS: FENCE_READ_DEADLINE_MS, signal: 'deadline' }])
    expect(state.log[1]).to.deep.equal(['insertOne', { a: 1 }, { comment: { tag: FENCED_WRITE_COMMENT }, maxTimeMS: WRITE_TIMEOUT_MS, signal: 'deadline' }])
    expect(FENCE_READ_DEADLINE_MS).to.equal(2000)
    expect(WRITE_TIMEOUT_MS).to.equal(5000)
  })

  it('a fence read that gets no answer is aborted at 2 s, so it gives its connection back, and the write is refused (the driver ignores timeoutMS from 7.8)', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      const { state, c } = setup('stalled')
      readSignals.length = 0
      const write = c.insertOne({ a: 1 }).then(() => undefined, (e: unknown) => e)
      await Promise.resolve()
      const signal = readSignals[0]!
      clock.tick(FENCE_READ_DEADLINE_MS - 1)
      expect(signal.aborted).to.equal(false)
      clock.tick(1)
      expect(signal.aborted).to.equal(true)
      expect((signal.reason as Error).name).to.equal('MongoOperationTimeoutError')
      expect(await write).to.be.instanceOf(ServiceUnavailableError)
      expect(state.log.map((l) => l[0])).to.deep.equal(['fence-read'])
    } finally {
      clock.restore()
    }
  })

  it('a draining write that never settles is aborted at 5 s, wherever it waits in the driver; the caller own signal still aborts it', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      const { c } = setup({ mode: 'draining' })
      signals.length = 0
      await c.insertOne({ a: 1 })
      const signal = signals[0]!
      clock.tick(WRITE_TIMEOUT_MS - 1)
      expect(signal.aborted).to.equal(false)
      clock.tick(1)
      expect(signal.aborted).to.equal(true)
      expect((signal.reason as Error).name).to.equal('MongoOperationTimeoutError')
      const caller = new AbortController()
      await c.insertOne({ a: 2 }, { signal: caller.signal })
      caller.abort(new Error('caller gave up'))
      expect(signals[1]!.aborted).to.equal(true)
      const active = setup({ mode: 'active' })
      signals.length = 0
      await active.c.insertOne({ a: 3 })
      expect(signals).to.deep.equal([])
    } finally {
      clock.restore()
    }
  })

  it('an active store puts no deadline on any write (a long updateMany is not cut short); a store being moved does; both tag the write', async () => {
    const active = setup({ mode: 'active' })
    await active.c.updateMany({}, { $set: { b: 1 } })
    await active.c.deleteMany({})
    await active.c.bulkWrite([])
    const tag = { comment: { tag: FENCED_WRITE_COMMENT } }
    expect(active.state.log.filter((l) => l[0] !== 'fence-read')).to.deep.equal([['updateMany', {}, { $set: { b: 1 } }, tag], ['deleteMany', {}, tag], ['bulkWrite', [], tag]])
    const moving = setup({ mode: 'draining' })
    await moving.c.updateMany({}, { $set: { b: 1 } })
    expect(moving.state.log[1]).to.deep.equal(['updateMany', {}, { $set: { b: 1 } }, { ...tag, maxTimeMS: 5000, signal: 'deadline' }])
  })

  it('tags a write inside a transaction, and whatever kind of comment the caller passed (none, string, object)', async () => {
    const { state, c } = setup({ mode: 'active' })
    await c.insertOne({}, { session: { inTransaction: () => true } })
    await c.insertOne({}, { comment: 'mine' } as never)
    await c.insertOne({}, { comment: { a: 1 } } as never)
    await c.insertOne({}, { comment: 7 } as never)
    const comments = [1, 3, 5, 7].map((i) => (state.log[i]?.[2] as { comment: unknown }).comment)
    expect(comments).to.deep.equal([
      { tag: FENCED_WRITE_COMMENT }, { tag: FENCED_WRITE_COMMENT, caller: 'mine' },
      { tag: FENCED_WRITE_COMMENT, caller: { a: 1 } }, { tag: FENCED_WRITE_COMMENT, caller: 7 },
    ])
    expect(comments.every(isFencedWriteComment)).to.equal(true)
    expect(isFencedWriteComment('mine')).to.equal(false)
    expect(isFencedWriteComment(null)).to.equal(false)
  })

  it('refuses drop and rename (the driver cannot tag them) while the store is being moved, and allows them when active', async () => {
    const moving = setup({ mode: 'draining' })
    for (const m of ['drop', 'rename'] as const) {
      let err: unknown
      await (moving.c as unknown as Record<string, () => Promise<unknown>>)[m]!().catch((e: unknown) => { err = e })
      expect(err).to.be.instanceOf(DocStoreFencedError)
    }
    expect(moving.state.log.filter((l) => l[0] === 'drop' || l[0] === 'rename')).to.have.length(0)
    const active = setup({ mode: 'active' })
    await (active.c as unknown as { drop(): Promise<unknown> }).drop()
    expect(active.state.log.some((l) => l[0] === 'drop')).to.equal(true)
  })

  it('while armed the client bounds the wait queue, makes no overload retries and names its connections; off, it adds nothing', () => {
    expect(fenceClientOptions()).to.deep.equal({ waitQueueTimeoutMS: FENCE_WAIT_QUEUE_MS, maxAdaptiveRetries: 0, appName: 'pipeshub-fenced' })
    process.env.DOC_STORE_FENCE = 'off'
    try { expect(fenceClientOptions()).to.deep.equal({}) } finally { process.env.DOC_STORE_FENCE = 'on' }
  })

  it('the cutover wait is the visibility window plus what the armed application client can hold a write, from its resolved options', () => {
    const mongoOptions = new MongoClient('mongodb://localhost:27017', { ...APP_MONGO_DEFAULT_OPTIONS, ...fenceClientOptions() }).options
    expect(mongoOptions.retryWrites).to.equal(true)
    // two attempts of 5 s selection + 10 s wait queue, and the 45 s a sent first attempt can take to fail
    expect(fenceSendMs(mongoOptions)).to.equal(2 * (5000 + 10000) + 45000)
    expect(fenceCutoverWaitMs(mongoOptions)).to.equal(77_500)
    expect(fenceCutoverWaitMs({ ...mongoOptions, retryWrites: false })).to.equal(FENCE_VISIBLE_MS + 15000)
    // unarmed: the wait queue is unbounded, so is the send time
    expect(fenceSendMs(new MongoClient('mongodb://localhost:27017').options)).to.equal(Infinity)
  })

  it('the send bound follows the driver: opening a connection is inside the wait queue, a retry can follow a sent attempt by the socket timeout, overload retries add attempts and backoff', () => {
    const o = { waitQueueTimeoutMS: 10000, serverSelectionTimeoutMS: 5000, socketTimeoutMS: 45000, retryWrites: true, maxAdaptiveRetries: 0 }
    expect(fenceSendMs({ ...o, connectTimeoutMS: 30000 } as typeof o)).to.equal(2 * 15000 + 45000)
    // the driver's default of 2 overload retries: 3 attempts, each retry after a sent attempt and a backoff
    expect(fenceSendMs({ ...o, maxAdaptiveRetries: 2 })).to.equal(3 * 15000 + 2 * (45000 + DRIVER_MAX_BACKOFF_MS))
    expect(fenceSendMs({ ...o, retryWrites: false, maxAdaptiveRetries: 2 })).to.equal(15000)
    // an unbounded wait that counts gives no bound; a missing option gives none either (NaN), never a short one
    expect(fenceSendMs({ ...o, socketTimeoutMS: 0 })).to.equal(Infinity)
    expect(fenceSendMs({ ...o, socketTimeoutMS: 0, retryWrites: false })).to.equal(15000)
    expect(fenceSendMs({ ...o, serverSelectionTimeoutMS: 0 })).to.equal(Infinity)
    expect(Number.isFinite(fenceSendMs({ ...o, maxAdaptiveRetries: undefined } as unknown as typeof o))).to.equal(false)
  })

  it('the cutover waits the read deadline + trust window before it looks for tagged writes', () => {
    expect(FENCE_VISIBLE_MS).to.equal(FENCE_READ_DEADLINE_MS + ACTIVE_FENCE_TRUST_MS)
    expect(FENCE_VISIBLE_MS).to.equal(2500)
  })

  it('an older read that finishes late with active does not re-trust active after a newer draining one', async () => {
    setFenceTrustMsForTests(60000)
    try {
      const resolvers: Array<(d: { mode: string }) => void> = []
      let reads = 0
      const db = { collection: () => ({ findOne: () => new Promise((res) => { reads += 1; resolvers.push(res as never) }) }) }
      const older = assertMongoWritable(db as never)
      const newer = assertMongoWritable(db as never)
      resolvers[1]!({ mode: 'draining' })
      await newer
      resolvers[0]!({ mode: 'active' })
      await older
      await Promise.resolve(); const third = assertMongoWritable(db as never)
      resolvers[2]!({ mode: 'draining' })
      await third
      expect(reads).to.equal(3) // the stale active was not trusted: the next write read the fence again
    } finally {
      setFenceTrustMsForTests(0)
    }
  })

  it('a newer read still in flight when a draining answer lands does not re-trust active either', async () => {
    setFenceTrustMsForTests(60000)
    try {
      const resolvers: Array<(d: { mode: string }) => void> = []
      let reads = 0
      const db = { collection: () => ({ findOne: () => new Promise((res) => { reads += 1; resolvers.push(res as never) }) }) }
      const older = assertMongoWritable(db as never)
      const newer = assertMongoWritable(db as never)
      resolvers[0]!({ mode: 'draining' }) // the older read sees the move
      await older
      resolvers[1]!({ mode: 'active' }) // the newer one was served before it, and answers last
      await newer
      await Promise.resolve(); const third = assertMongoWritable(db as never)
      resolvers[2]!({ mode: 'draining' })
      await third
      expect(reads).to.equal(3) // the stale active was not trusted: the next write read the fence again
    } finally {
      setFenceTrustMsForTests(0)
    }
  })

  it('a missing fence document means active', async () => {
    const { state, c } = setup(null)
    await c.updateOne({ a: 1 }, { $set: { b: 1 } })
    expect(state.log[1]).to.deep.equal(['updateOne', { a: 1 }, { $set: { b: 1 } }, { comment: { tag: FENCED_WRITE_COMMENT } }])
  })

  it('keeps the options the caller passed and a timeout it set; skips the deadline inside a transaction (while the store is being moved)', async () => {
    const { state, c } = setup({ mode: 'draining' })
    await c.insertOne({}, { ordered: false })
    expect(state.log[1]?.[2]).to.deep.equal({ ordered: false, comment: { tag: FENCED_WRITE_COMMENT }, maxTimeMS: 5000, signal: 'deadline' })
    await c.insertOne({}, { maxTimeMS: 100 })
    expect(state.log[3]?.[2]).to.deep.equal({ maxTimeMS: 100, comment: { tag: FENCED_WRITE_COMMENT } })
    const session = { inTransaction: () => true }
    await c.insertOne({}, { session })
    expect(state.log[5]?.[2]).to.deep.equal({ session, comment: { tag: FENCED_WRITE_COMMENT } })
  })

  it('pads omitted arguments so the options land in place (deleteMany())', async () => {
    const { state, c } = setup({ mode: 'draining' })
    await c.deleteMany()
    expect(state.log[1]).to.deep.equal(['deleteMany', undefined, { comment: { tag: FENCED_WRITE_COMMENT }, maxTimeMS: 5000, signal: 'deadline' }])
  })

  it('refuses every write while read-only, and answers a retired store with the fenced error; nothing is written', async () => {
    const ro = setup({ mode: 'readonly' })
    expect(await ro.c.insertOne({}).catch((e) => e)).to.be.instanceOf(DocStoreReadOnlyError)
    expect(ro.state.log.filter((l) => l[0] === 'insertOne')).to.have.length(0)
    const retired = setup({ mode: 'retired' })
    expect(await retired.c.updateOne({}, {}).catch((e) => e)).to.be.instanceOf(DocStoreFencedError)
    expect(retired.state.log.filter((l) => l[0] === 'updateOne')).to.have.length(0)
  })

  it('fails closed when the fence cannot be read', async () => {
    const { state, c } = setup(new Error('timed out'))
    expect(await c.insertOne({}).catch((e) => e)).to.be.instanceOf(ServiceUnavailableError)
    expect(state.log.filter((l) => l[0] === 'insertOne')).to.have.length(0)
  })

  it('does not touch reads, and does not fence the fence collection itself', async () => {
    const { state, c } = setup({ mode: 'readonly' })
    expect(await c.findOne()).to.equal('read')
    const fence = new (Object.getPrototypeOf(c).constructor)(FENCE_COLLECTION)
    await fence.insertOne({ _id: 'fence', mode: 'active' })
    expect(state.log.map((l) => l[0])).to.deep.equal(['insertOne'])
  })

  it('trusts an active answer for a moment (a burst of writes pays for one read) and re-reads a refusal every time', async () => {
    setFenceTrustMsForTests(500)
    try {
      let reads = 0
      const db = (mode: string) => ({ collection: () => ({ findOne: async () => ((reads += 1), { mode, epoch: 1 }) }) })
      await assertMongoWritable(db('active') as never)
      await assertMongoWritable(db('active') as never)
      expect(reads).to.equal(1)
      forgetFenceCache()
      reads = 0
      for (let i = 0; i < 3; i++) await assertMongoWritable(db('retired') as never).catch(() => undefined)
      expect(reads).to.equal(3)
    } finally {
      setFenceTrustMsForTests(0)
    }
  })

  it('a draining answer is not trusted: the next write after a move to readonly is refused', async () => {
    setFenceTrustMsForTests(60000)
    try {
      let mode = 'draining'
      const db = { collection: () => ({ findOne: async () => ({ mode }) }) }
      expect(await assertMongoWritable(db as never)).to.equal('draining')
      mode = 'readonly'
      let err: unknown
      await assertMongoWritable(db as never).catch((e) => { err = e })
      expect(err).to.be.instanceOf(DocStoreReadOnlyError)
    } finally {
      setFenceTrustMsForTests(0)
    }
  })

  it('assertMongoWritable refuses a read that came back late', async () => {
    const slow = { collection: () => ({ findOne: async () => { await new Promise((r) => setTimeout(r, 30)); return { mode: 'active' } } }) }
    const realNow = process.hrtime.bigint
    let calls = 0
    process.hrtime.bigint = (() => BigInt(calls++ === 0 ? 0 : 2_500_000_000)) as typeof process.hrtime.bigint
    try {
      expect(await assertMongoWritable(slow).catch((e) => e)).to.be.instanceOf(ServiceUnavailableError)
    } finally {
      process.hrtime.bigint = realNow
    }
  })

  it('wraps each driver method once even if installed twice', async () => {
    const state = { fence: { mode: 'active' } as Fence, log: [] as unknown[][] }
    const Col = makeCollectionClass(state)
    const f = fresh()
    f.installMongoFence(Col)
    f.installMongoFence(Col)
    await new Col('t').insertOne({})
    expect(state.log.filter((l) => l[0] === 'fence-read')).to.have.length(1)
    expect(typeof installMongoFence).to.equal('function')
  })

  it('is off unless DOC_STORE_FENCE=on, and off wraps nothing, reads no fence, adds no timeout', async () => {
    delete process.env.DOC_STORE_FENCE
    expect(fresh().mongoFenceArmed()).to.equal(false)
    process.env.DOC_STORE_FENCE = 'off'
    try {
      const state = { fence: { mode: 'readonly' } as Fence, log: [] as unknown[][] }
      const Col = makeCollectionClass(state)
      const f = fresh()
    f.setFenceTrustMsForTests(0)
    f.installMongoFence(Col)
      await new Col('t').insertOne({ a: 1 })
      expect(state.log).to.deep.equal([['insertOne', { a: 1 }]])
      expect(fresh().mongoFenceArmed()).to.equal(false)
    } finally {
      process.env.DOC_STORE_FENCE = 'on'
    }
    expect(fresh().mongoFenceArmed()).to.equal(true)
  })

  describe('consumers pause while the store is moved (F3)', () => {
    // the fence a consumer reads: the same collection API the wrapped driver reads it through
    // the module stays cached for later suites in this worker: leave no instance pointing a consumer at a frozen fence
    const opened: Array<ReturnType<typeof fresh>> = []
    afterEach(() => { for (const f of opened.splice(0)) f.setConsumerPauseDb(undefined) })
    after(() => { delete require.cache[require.resolve('../../../src/libs/repositories/fence')] })
    const armed = (state: { fence: Fence; log: unknown[][] }) => {
      const f = fresh()
      opened.push(f)
      f.setFenceTrustMsForTests(0)
      f.installMongoFence(makeCollectionClass(state))
      f.setConsumerPauseDb(new (makeCollectionClass(state))('x').s.db as never)
      return f
    }

    it('a consumer holds off while the fence is draining, read-only or retired, and goes on when it is active or missing', async () => {
      for (const [fence, moving] of [[{ mode: 'draining' }, true], [{ mode: 'readonly' }, true], [{ mode: 'retired' }, true], [{ mode: 'active' }, false], [null, false]] as const) {
        const f = armed({ fence, log: [] })
        expect(await f.mongoStoreMoving(), JSON.stringify(fence)).to.equal(moving)
      }
    })

    it('does not hold off when the fence is off in this process, or when the fence cannot be read (writes are refused then anyway)', async () => {
      const off = fresh()
      opened.push(off)
      off.setConsumerPauseDb(new (makeCollectionClass({ fence: { mode: 'readonly' }, log: [] }))('x').s.db as never)
      expect(await off.mongoStoreMoving()).to.equal(false)
      expect(await armed({ fence: new Error('down'), log: [] }).mongoStoreMoving()).to.equal(false)
    })

    it('a pause holds through a failed fence read and ends only on active', async () => {
      const state = { fence: { mode: 'draining' } as Fence, log: [] as unknown[][] }
      const f = armed(state)
      setTimeout(() => { state.fence = new Error('primary stepping down') }, 15)
      setTimeout(() => { state.fence = { mode: 'active' } }, 60)
      const t0 = Date.now()
      expect(await f.untilMongoWritable(() => true, 5)).to.equal(true)
      expect(Date.now() - t0, 'released at active, not at the failed read').to.be.at.least(55)
      expect(state.log.filter((l) => l[0] === 'fence-read').length).to.be.greaterThan(4)
    })

    it('waits until the store is writable again, and stops waiting when the consumer stops', async () => {
      const state = { fence: { mode: 'readonly' } as Fence, log: [] as unknown[][] }
      const f = armed(state)
      setTimeout(() => { state.fence = { mode: 'active' } }, 30)
      expect(await f.untilMongoWritable(() => true, 5)).to.equal(true)
      expect(state.log.filter((l) => l[0] === 'fence-read').length).to.be.greaterThan(1)
      state.fence = { mode: 'retired' }
      let running = true
      setTimeout(() => { running = false }, 30)
      expect(await f.untilMongoWritable(() => running, 5)).to.equal(false)
    })
  })

  after(() => fileEnv.restore())
})
