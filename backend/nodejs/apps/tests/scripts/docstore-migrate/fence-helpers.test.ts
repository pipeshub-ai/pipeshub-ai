import 'reflect-metadata'
import { expect } from 'chai'
import { FENCE_WAIT_QUEUE_MS, fenceCutoverWaitMs } from '../../../src/libs/repositories/fence'
import { FENCED_APP_NAME, fenceClientOptions } from '../../../src/libs/repositories/fence'
import { drain } from '../../../src/scripts/docstore-migrate/drain'
import { resolveChange } from '../../../src/scripts/docstore-migrate/follow'
import { appClients, describeClients, fenceTestMs, fenceTuning, sleep } from '../../../src/scripts/docstore-migrate/fence'
import { nonObjectIdSample } from '../../../src/scripts/docstore-migrate/preflight'

/** A runtime whose MongoDB answers every `$currentOp` aggregate with `rows`. */
const rtWith = (rows: unknown[], options: Record<string, unknown> = {}, mongoUri = 'mongodb://localhost:27017/es') => {
  const admin = { aggregate: () => ({ toArray: async () => rows }) }
  return {
    cfg: { mongoUri, appMongoUri: mongoUri },
    mongo: { db: () => admin },
    db: () => ({ client: { options, db: () => admin } }),
  } as never
}

describe('docstore-migrate fence helpers', () => {
  const saved = { hooks: process.env.MIGRATE_TEST_HOOKS, opts: process.env.MIGRATE_FENCE_CLIENT_OPTIONS, ms: process.env.MIGRATE_FENCE_TEST_MS }
  afterEach(() => {
    for (const [k, v] of [['MIGRATE_TEST_HOOKS', saved.hooks], ['MIGRATE_FENCE_CLIENT_OPTIONS', saved.opts], ['MIGRATE_FENCE_TEST_MS', saved.ms]] as const)
      if (v === undefined) delete process.env[k]
      else process.env[k] = v
  })

  it('the dwell is computed from the application\'s client options, not this tool\'s own client', () => {
    // this tool's client does not retry writes and waits 8 s for a server; the application retries and waits 5 s
    const tool = { connectTimeoutMS: 10000, serverSelectionTimeoutMS: 8000, retryWrites: false, waitQueueTimeoutMS: 0 }
    const o = fenceTuning.clientOptions(rtWith([], tool))
    expect(o).to.deep.equal({ waitQueueTimeoutMS: FENCE_WAIT_QUEUE_MS, serverSelectionTimeoutMS: 5000, socketTimeoutMS: 45000, retryWrites: true, maxAdaptiveRetries: 0 })
    // 2.5 s for every writer to see the fence, then twice (a retry) the 5 s selection and 10 s queue, and the 45 s socket timeout between
    expect(fenceCutoverWaitMs(o)).to.equal(77_500)
  })

  it('options in the URI that the application would also read count: a URI without write retries leaves one attempt', () => {
    const o = fenceTuning.clientOptions(rtWith([], {}, 'mongodb://localhost:27017/es?retryWrites=false'))
    expect(o).to.include({ retryWrites: false, serverSelectionTimeoutMS: 5000 })
    expect(fenceCutoverWaitMs(o)).to.equal(2500 + 5000 + 10000)
  })

  it('test hooks shorten the client options only when both variables are set', () => {
    process.env.MIGRATE_FENCE_CLIENT_OPTIONS = JSON.stringify({ waitQueueTimeoutMS: 100 })
    expect(fenceTuning.clientOptions(rtWith([]))).to.include({ waitQueueTimeoutMS: FENCE_WAIT_QUEUE_MS })
    process.env.MIGRATE_TEST_HOOKS = '1'
    expect(fenceTuning.clientOptions(rtWith([]))).to.deep.equal({ waitQueueTimeoutMS: 100 })
  })

  it('MIGRATE_FENCE_TEST_MS shortens the cutover waits only with the hooks on, and only as a non-negative whole number', () => {
    process.env.MIGRATE_FENCE_TEST_MS = '200'
    expect(fenceTestMs()).to.equal(undefined)
    process.env.MIGRATE_TEST_HOOKS = '1'
    expect(fenceTestMs()).to.equal(200)
    process.env.MIGRATE_FENCE_TEST_MS = '0'
    expect(fenceTestMs()).to.equal(0)
    delete process.env.MIGRATE_FENCE_TEST_MS
    expect(fenceTestMs()).to.equal(undefined)
    for (const bad of ['-1', 'abc', '1.5', '1e3', ' 5', 'Infinity'])
      process.env.MIGRATE_FENCE_TEST_MS = bad,
        expect(() => fenceTestMs(), bad).to.throw(/MIGRATE_FENCE_TEST_MS/)
  })

  it('counts the operations $currentOp lists as fenced writes', async () => {
    expect(await fenceTuning.fencedOpsRunning(rtWith([{}, {}]))).to.equal(2)
    expect(await fenceTuning.fencedOpsRunning(rtWith([]))).to.equal(0)
  })

  it('logs one JSON line per event on stderr', () => {
    const write = process.stderr.write
    const lines: string[] = []
    process.stderr.write = ((s: string) => (lines.push(s), true)) as never
    try {
      fenceTuning.log('waiting', { running: 2 })
    } finally {
      process.stderr.write = write
    }
    expect(JSON.parse(lines[0]!)).to.deep.equal({ event: 'waiting', running: 2 })
  })

  it('sleep waits and resolves', async () => {
    const t = Date.now()
    await sleep.ms(20)
    expect(Date.now() - t).to.be.at.least(15)
  })

  it('finds the application\'s connections, by name or by Node driver, and not this tool, mongosh or other drivers', async () => {
    const found = await appClients(
      rtWith([
        { appName: 'pipeshub-app', client: '10.0.0.1:1' },
        { appName: 'pipeshub-slack', client: '10.0.0.2:1' },
        { appName: 'renamed-in-uri', client: '10.0.0.3:1', clientMetadata: { driver: { name: 'nodejs|mongosh' } } },
        { appName: 'hidden', client: '10.0.0.4:1', clientMetadata: { driver: { name: 'nodejs' } } },
        { appName: 'docstore-migrate', client: '10.0.0.5:1', clientMetadata: { driver: { name: 'nodejs' } } },
        { appName: 'backup', client: '10.0.0.6:1', clientMetadata: { driver: { name: 'PyMongo' } } },
        { client: '10.0.0.1:1', appName: 'pipeshub-app' },
      ]),
    )
    expect(found.map((c) => c.client)).to.deep.equal(['10.0.0.1:1', '10.0.0.2:1', '10.0.0.4:1'])
  })

  it('an armed client names its connections so that the cutover tool can tell it from one that is not', () => {
    const saved = process.env.DOC_STORE_FENCE
    try {
      process.env.DOC_STORE_FENCE = 'on'
      expect(fenceClientOptions()).to.deep.equal({ waitQueueTimeoutMS: FENCE_WAIT_QUEUE_MS, maxAdaptiveRetries: 0, appName: FENCED_APP_NAME })
      delete process.env.DOC_STORE_FENCE
      expect(fenceClientOptions()).to.deep.equal({})
    } finally {
      if (saved === undefined) delete process.env.DOC_STORE_FENCE
      else process.env.DOC_STORE_FENCE = saved
    }
  })

  it('an update that arrives without its document is read again: written when it is there, removed when it is gone', async () => {
    const calls: unknown[] = []
    const rt = (found: unknown) => ({ mongo: { db: (d: string) => ({ collection: (c: string) => ({ findOne: async (f: unknown) => (calls.push([d, c, f]), found) }) }) } }) as never
    const ev = (extra: Record<string, unknown>) => ({ operationType: 'update', ns: { db: 'es', coll: 'users' }, documentKey: { _id: 'u1' }, ...extra }) as never
    expect(await resolveChange(rt(null), ev({ fullDocument: { a: 1 } }))).to.deep.equal({ op: 'upsert', doc: { a: 1 } })
    expect(calls, 'no extra read when the event has its document').to.have.length(0)
    expect(await resolveChange(rt({ _id: 'u1', a: 2 }), ev({}))).to.deep.equal({ op: 'upsert', doc: { _id: 'u1', a: 2 } })
    expect(await resolveChange(rt({ _id: 'u1', a: 2 }), ev({ fullDocument: null }))).to.deep.equal({ op: 'upsert', doc: { _id: 'u1', a: 2 } })
    expect(calls).to.deep.equal([['es', 'users', { _id: 'u1' }], ['es', 'users', { _id: 'u1' }]])
    expect(await resolveChange(rt(null), ev({}))).to.deep.equal({ op: 'delete' })
    expect(await resolveChange(rt({ a: 1 }), ev({ operationType: 'delete' }))).to.deep.equal({ op: 'delete' })
  })

  it('a forced drain closes only the sessions that are still running', async () => {
    const filters: any[] = []
    let finds = 0
    const sessions = {
      find: () => ({ limit: () => ({ toArray: async () => (finds++ === 0 ? [{ _id: 's1' }] : []) }) }),
      updateMany: async (f: unknown) => (filters.push(f), { modifiedCount: 1 }),
    }
    const fence = { findOne: async () => ({ mode: 'draining', epoch: 1 }), updateOne: async () => ({ matchedCount: 1, modifiedCount: 1 }), countDocuments: async () => 1 }
    const rt = {
      db: () => ({ collection: (n: string) => (n === 'chatSessions' ? sessions : fence) }),
      mongo: { db: () => ({ aggregate: () => ({ toArray: async () => [] }) }) },
    } as never
    const r = await drain(rt, { waitMs: 0, force: true, log: () => undefined, settleMs: 0, pollMs: 1 })
    expect(r.stoppedRuns).to.equal(1)
    expect(filters[0]._id).to.deep.equal({ $in: ['s1'] })
    expect(filters[0].status, 'a session that finished meanwhile is not matched').to.equal('Inprogress')
    expect(filters[0].lastActivityAt.$gt).to.be.a('number')
  })

  it('describes the connections, three at most', () => {
    expect(describeClients([{ appName: 'a', client: '1' }])).to.equal('1 application connection to MongoDB (1)')
    const four = ['1', '2', '3', '4'].map((client) => ({ appName: 'a', client }))
    expect(describeClients(four)).to.equal('4 application connections to MongoDB (1, 2, 3, …)')
    expect(describeClients([{ appName: 'only-name', client: '' }])).to.contain('only-name')
  })

  it('names the type of an _id that is not an ObjectId', async () => {
    const db = {
      collection: () => ({
        find: () => ({ limit: () => ({ toArray: async () => [{ _id: 'a'.repeat(24) }, { _id: 5 }, { _id: { _bsontype: 'UUID', toString: () => 'u' } }] }) }),
      }),
    } as never
    const sample = await nonObjectIdSample(db, 'users')
    expect(sample.map((s) => s.type)).to.deep.equal(['string', 'number', 'UUID'])
    expect(sample[0]!.value).to.equal('a'.repeat(24))
  })
})
