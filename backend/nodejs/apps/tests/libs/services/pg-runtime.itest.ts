/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import { randomBytes } from 'node:crypto'
import {
  PostgresDistributedKeyValueStore,
} from '../../../src/libs/keyValueStore/providers/PostgresDistributedKeyValueStore'
import {
  BasePgQueueConsumerConnection, BasePgQueueProducerConnection, PgQueueAdminService,
} from '../../../src/libs/services/pg-queue.service'
import { KeyAlreadyExistsError, KeyNotFoundError } from '../../../src/libs/errors/etcd.errors'
import { Logger } from '../../../src/libs/services/logger.service'
import { activeUnit, configurePg } from '../../../src/libs/db'
import { ensurePgRuntime } from '../../../src/libs/db/runtime-boot'
import { Client } from 'pg'
import type { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service'
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext'
import { PgControlPlaneTransaction } from '../../../src/libs/repositories/control-plane/control-plane-transaction/pg'
import { PgAuditChainStore } from '../../../src/libs/repositories/agent-harness/audit/pg'
import { AUDIT_LINK_DEFER_MS, auditLinkDefer } from '../../../src/libs/repositories/agent-harness/audit/mongo'
import { ChainConfigAuditLog } from '../../../src/modules/agent-harness/adapters/chain-config-audit-log'
import { actorRefOfUser, orgScope } from '../../../src/modules/control-plane/domain/config-change'
import { canonicalDigest } from '../../../src/libs/utils/canonical-json'
import { getPlatformSettingsFromStore, savePlatformSettings } from '../../../src/modules/configuration_manager/utils/util'

/**
 * The key-value store and the work queue on a real PostgreSQL. PG_RUNTIME_TEST_URL is the node login
 * (`postgresql://pipeshub_node_login@host:port/db`) of a database migrated to the heads, reached directly (no pooler).
 * The Python suite (tests/integration/pg_runtime) runs the same contract on the same tables.
 */
const URL = process.env.PG_RUNTIME_TEST_URL ?? ''
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))
const logger = Logger.getInstance({ service: 'pg-runtime-itest' })
const SER = (v: unknown) => Buffer.from(JSON.stringify(v))
const DE = (b: Buffer) => JSON.parse(b.toString())

class Producer extends BasePgQueueProducerConnection {}
class Consumer extends BasePgQueueConsumerConnection {}

async function until(cond: () => boolean, ms = 15000): Promise<void> {
  const end = Date.now() + ms
  while (!cond()) {
    if (Date.now() > end) throw new Error('condition not reached in time')
    await sleep(50)
  }
}

(URL ? describe : describe.skip)('PostgreSQL key-value store and work queue', function () {
  this.timeout(60000)
  let p: string
  let secretKeyBefore: string | undefined
  before(() => {
    // The Labs-flag write seals its settings with the secret key ring, which refuses to run without a key.
    secretKeyBefore = process.env.SECRET_KEY
    process.env.SECRET_KEY ??= 'pg-runtime-itest-secret-key'
    process.env.PG_NODE_URL = URL
    process.env.PG_POOLER = 'none'
    process.env.PG_QUEUE_RETRY_BASE_S = '0.1'
    process.env.MAX_DELIVERY_ATTEMPTS = '3'
    process.env.PG_LISTEN_URL = URL
  })
  beforeEach(() => { p = `/n${randomBytes(5).toString('hex')}/` })
  after(() => {
    if (secretKeyBefore === undefined) delete process.env.SECRET_KEY
    else process.env.SECRET_KEY = secretKeyBefore
    return configurePg(undefined)
  })

  describe('key-value store', () => {
    it('creates once, updates only what exists, deletes', async () => {
      const s = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      await s.createKey(`${p}k`, { n: 1 })
      let err: unknown
      try { await s.createKey(`${p}k`, { n: 2 }) } catch (e) { err = e }
      expect(err).to.be.instanceOf(KeyAlreadyExistsError)
      expect(await s.getKey(`${p}k`)).to.deep.equal({ n: 1 })
      await s.updateValue(`${p}k`, { n: 3 })
      expect(await s.getKey(`${p}k`)).to.deep.equal({ n: 3 })
      err = undefined
      try { await s.updateValue(`${p}missing`, 1) } catch (e) { err = e }
      expect(err).to.be.instanceOf(KeyNotFoundError)
      await s.deleteKey(`${p}k`)
      expect(await s.getKey(`${p}k`)).to.equal(null)
    })

    it('lists a directory and treats glob and SQL wildcards literally', async () => {
      const s = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      for (const k of ['d/a', 'd/b', 'd/sub/c', 'other', 'w/a*b', 'w/a%b', 'w/axb']) await s.createKey(p + k, 1)
      expect((await s.listKeysInDirectory(`${p}d`)).sort()).to.deep.equal([`${p}d/a`, `${p}d/b`, `${p}d/sub/c`])
      expect((await s.listKeysInDirectory(`${p}w`)).sort()).to.deep.equal([`${p}w/a%b`, `${p}w/a*b`, `${p}w/axb`])
      expect(await s.getAllKeys()).to.include(`${p}other`)
    })

    it('compareAndSet claims an absent key once and swaps only on a match', async () => {
      const s = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      expect(await s.compareAndSet(`${p}c`, null, 'a')).to.equal(true)
      expect(await s.compareAndSet(`${p}c`, null, 'b')).to.equal(false)
      expect(await s.compareAndSet(`${p}c`, 'x', 'b')).to.equal(false)
      expect(await s.compareAndSet(`${p}c`, 'a', 'b')).to.equal(true)
      expect(await s.getKey(`${p}c`)).to.equal('b')
    })

    it('fires watches for its own writes and delivers another store\'s published change', async () => {
      const a = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      const b = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      const seen: unknown[] = []
      await a.watchKey(`${p}w`, (v) => seen.push(v))
      await a.createKey(`${p}w`, 1)
      await a.updateValue(`${p}w`, 2)
      await a.deleteKey(`${p}w`)
      expect(seen).to.deep.equal([1, 2, null])
      const got: string[] = []
      await a.subscribeChanges((k) => got.push(k))
      await sleep(500)
      await b.publishCacheInvalidation(`${p}changed`)
      await until(() => got.includes(`${p}changed`))
      await a.disconnect()
    })

    it('shares its entries with the Python store: the bytes are the caller\'s serializer output', async () => {
      const s = new PostgresDistributedKeyValueStore<string>((v) => Buffer.from(v), (b) => b.toString())
      await s.createKey(`${p}raw`, '{"x":1}')
      expect(await s.getKey(`${p}raw`)).to.equal('{"x":1}')
    })

    it('runs every operation in the unit of work already open in the context, and commits or rolls back with it', async () => {
      const s = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      const everyOperation = async () => {
        await s.createKey(`${p}u`, 1)
        await s.updateValue(`${p}u`, 2)
        expect(await s.compareAndSet(`${p}u`, 2, 3)).to.equal(true)
        expect(await s.getKey(`${p}u`)).to.equal(3)
        expect(await s.listKeysInDirectory(p)).to.deep.equal([`${p}u`])
        await s.publishCacheInvalidation(`${p}u`)
        expect(await s.healthCheck()).to.equal(true)
      }
      let err: unknown
      try {
        await ensurePgRuntime().withUow({ preOrg: true, write: true }, async () => {
          await everyOperation()
          throw new Error('roll back')
        })
      } catch (e) { err = e }
      expect((err as Error).message).to.equal('roll back')
      expect(await s.getKey(`${p}u`)).to.equal(null)
      await ensurePgRuntime().withUow({ preOrg: true, write: true }, async () => {
        await everyOperation()
        await s.deleteKey(`${p}u`)
        await s.createKey(`${p}kept`, 4)
      })
      expect(await s.getKey(`${p}u`)).to.equal(null)
      expect(await s.getKey(`${p}kept`)).to.equal(4)
    })

    it('in the caller\'s unit, a compare-and-set that loses a lock is false and leaves that unit usable; another error propagates', async () => {
      const s = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      await s.createKey(`${p}lock`, 1)
      const holder = new Client({ connectionString: URL })
      await holder.connect()
      try {
        await holder.query('BEGIN')
        await holder.query('SET LOCAL ROLE pipeshub_node')
        await holder.query('UPDATE platform.kv_entries SET updated_at = now() WHERE key = $1', [`${p}lock`])
        await ensurePgRuntime().withUow({ preOrg: true, write: true }, async (tx) => {
          await tx.query(`/* pipeshub:test.kv.lock_timeout */ SELECT set_config('lock_timeout', '200ms', true)`)
          expect(await s.compareAndSet(`${p}lock`, 1, 2)).to.equal(false)
          await s.createKey(`${p}after`, 3)
        })
      } finally {
        await holder.query('ROLLBACK')
        await holder.end()
      }
      expect(await s.getKey(`${p}lock`)).to.equal(1)
      expect(await s.getKey(`${p}after`)).to.equal(3)
      let err: unknown
      try {
        await ensurePgRuntime().withUow({ preOrg: true, write: true }, async () => {
          await s.createKey(`${p}gone`, 4)
          await s.compareAndSet(`${p}bad\u0000`, null, 5)
        })
      } catch (e) { err = e }
      expect(err).to.be.instanceOf(Error)
      expect(await s.getKey(`${p}gone`)).to.equal(null)
    })

    it('announces a write made in the caller\'s unit to watchers once, after it commits and outside it, and never when it rolls back', async () => {
      const s = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      const seen: Array<{ value: unknown; inUnit: boolean }> = []
      await s.watchKey(`${p}w`, (value) => seen.push({ value, inUnit: activeUnit() !== undefined }))
      try {
        await ensurePgRuntime().withUow({ preOrg: true, write: true }, async () => {
          await s.createKey(`${p}w`, 1)
          throw new Error('roll back')
        })
      } catch { /* expected */ }
      expect(seen).to.deep.equal([])
      await ensurePgRuntime().withUow({ preOrg: true, write: true }, async () => {
        await s.createKey(`${p}w`, 2)
        expect(seen).to.deep.equal([])
      })
      expect(seen).to.deep.equal([{ value: 2, inUnit: false }])
      seen.length = 0
      const value = { n: 3 }
      await ensurePgRuntime().withUow({ preOrg: true, write: true }, async () => {
        await s.updateValue(`${p}w`, value)
        value.n = 4
      })
      expect(seen).to.deep.equal([{ value: { n: 3 }, inUnit: false }])
      expect(await s.getKey(`${p}w`)).to.deep.equal({ n: 3 })
    })

    it('in the caller\'s unit, an entry that expires during the unit reads as absent and a set-if-absent replaces it', async () => {
      const s = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      await ensurePgRuntime().withUow({ preOrg: true, write: true }, async (tx) => {
        // an entry with an expiry (as the Python store writes one with a ttl), live when written
        await tx.query(
          `/* pipeshub:test.kv.ttl */ INSERT INTO platform.kv_entries (key, value, expires_at, updated_at)
           VALUES ($1, $2, now() + interval '1 hour', now())`,
          [`${p}ttl`, SER(1)])
        expect(await s.getKey(`${p}ttl`)).to.equal(1)
        // then it expires during the unit: after the unit began, before the next statement
        await tx.query(`/* pipeshub:test.kv.wait */ SELECT pg_sleep(0.05)`)
        const expired = await tx.query(
          `/* pipeshub:test.kv.expire */ UPDATE platform.kv_entries SET expires_at = statement_timestamp() - interval '1 millisecond'
           WHERE key = $1 AND expires_at > now()`,
          [`${p}ttl`])
        expect(expired.rowCount).to.equal(1)
        expect(await s.getKey(`${p}ttl`)).to.equal(null)
        expect(await s.listKeysInDirectory(p)).to.deep.equal([])
        let err: unknown
        try { await s.updateValue(`${p}ttl`, 2) } catch (e) { err = e }
        expect(err).to.be.instanceOf(KeyNotFoundError)
        expect(await s.compareAndSet(`${p}ttl`, 1, 2)).to.equal(false)
        expect(await s.compareAndSet(`${p}ttl`, null, 3)).to.equal(true)
      })
      expect(await s.getKey(`${p}ttl`)).to.equal(3)
    })

    it('saves a Labs flag as a control-plane write: the settings and their audit entry commit together', async () => {
      // hold the background audit link, as the other audit-chain tests do: the assertions read the staged entry
      auditLinkDefer.ms = 600_000
      try {
        const org = randomBytes(12).toString('hex')
        const s = new PostgresDistributedKeyValueStore<string>((v) => Buffer.from(v), (b) => b.toString())
        // savePlatformSettings reads and compare-and-sets through the service; these two calls are what it uses
        const kv = {
          get: (key: string) => s.getKey(key),
          compareAndSet: (key: string, expected: string | null, next: string) => s.compareAndSet(key, expected, next),
        } as unknown as KeyValueStoreService
        const cp = new PgControlPlaneTransaction({ audit: new ChainConfigAuditLog(new PgAuditChainStore()) })
        const inOrg = <T>(fn: () => Promise<T>) =>
          runWithOrgContext(makeOrgContext({ orgId: org, userId: 'u-admin', kind: 'user', source: 'jwt' }), fn)
        const { result } = await inOrg(() => cp.run({ orgId: org, actor: actorRefOfUser('u-admin') }, (tx) => Promise.resolve({
          result: tx.external(() => savePlatformSettings(kv, { featureFlags: { ENABLE_BETA_CONNECTORS: true } })),
          change: {
            scope: orgScope(org),
            object: { type: 'platform-settings', id: 'labs' },
            revisionFrom: null,
            revisionTo: null,
            changeDigest: canonicalDigest({ featureFlags: { ENABLE_BETA_CONNECTORS: true } }),
            changed: ['featureFlags.ENABLE_BETA_CONNECTORS'],
          },
        })))
        expect(result.value.featureFlags.ENABLE_BETA_CONNECTORS).to.equal(true)
        expect((await getPlatformSettingsFromStore(kv)).featureFlags.ENABLE_BETA_CONNECTORS).to.equal(true)
        // the audit entry is staged in the same unit; linking it into the chain is a later step
        const staged = await inOrg(() => ensurePgRuntime().withUow({ write: false }, (tx) => tx.query<{ n: string }>(
          `/* pipeshub:test.cp_committed */ SELECT (SELECT count(*) FROM harness.audit_pending WHERE org_id = $1)
             + (SELECT count(*) FROM harness.cp_org_heads WHERE org_id = $1 AND revision = 1) AS n`, [org])))
        expect(staged.rows[0]?.n).to.equal('2')
      } finally {
        auditLinkDefer.ms = AUDIT_LINK_DEFER_MS
      }
    })
  })

  describe('work queue', () => {
    const topic = () => `t-${randomBytes(4).toString('hex')}`
    const msg = (i: number) => ({ key: `k${i}`, value: { eventType: 'test', payload: { i } } })
    const consumers: Consumer[] = []
    afterEach(async () => { for (const c of consumers.splice(0)) await c.disconnect() })

    async function consume(group: string, t: string, handler: (m: { value: any }) => Promise<void>, o: Record<string, unknown> = {}, fromBeginning = true) {
      const c = new Consumer({ groupId: group, clientId: 'c1', claimMinIdleMs: 30000, ...o }, logger)
      consumers.push(c)
      await c.subscribe([t], fromBeginning)
      await c.consume(handler as never)
      return c
    }

    it('delivers every message to one consumer of a group, once, and to every group', async () => {
      const t = topic()
      const a: number[] = []
      const b: number[] = []
      const other: number[] = []
      await consume('g', t, async (m) => { a.push(m.value.payload.i) })
      await consume('g', t, async (m) => { b.push(m.value.payload.i) })
      await consume('g2', t, async (m) => { other.push(m.value.payload.i) })
      const prod = new Producer(logger)
      await prod.publishBatch(t, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9].map(msg))
      await until(() => a.length + b.length === 10 && other.length === 10)
      await sleep(300)
      expect([...a, ...b].sort((x, y) => x - y)).to.deep.equal([0, 1, 2, 3, 4, 5, 6, 7, 8, 9])
      expect(other.sort((x, y) => x - y)).to.deep.equal([0, 1, 2, 3, 4, 5, 6, 7, 8, 9])
    })

    it('replays what is retained to a group that starts late, and only the tail to an ephemeral one', async () => {
      const t = topic()
      const prod = new Producer(logger)
      await consume('keep', t, async () => undefined)
      await prod.publish(t, msg(1))
      const late: number[] = []
      const tail: number[] = []
      await consume('late', t, async (m) => { late.push(m.value.payload.i) })
      await consume('eph', t, async (m) => { tail.push(m.value.payload.i) }, { ephemeral: true }, false)
      await prod.publish(t, msg(2))
      await until(() => late.length === 2 && tail.length === 1)
      expect(late.sort()).to.deep.equal([1, 2])
      expect(tail).to.deep.equal([2])
    })

    it('calls the handler again after it throws, and gives up after MAX_DELIVERY_ATTEMPTS', async () => {
      const t = topic()
      let flaky = 0
      await consume('f', t, async () => { flaky++; if (flaky === 1) throw new Error('boom') })
      let always = 0
      await consume('a', t, async () => { always++; throw new Error('always') })
      await new Producer(logger).publish(t, msg(1))
      await until(() => flaky >= 2 && always >= 3)
      await sleep(1000)
      expect(flaky).to.equal(2)
      expect(always).to.equal(3)
    })

    describe('a handler whose database connection is cut', () => {
      // a superuser ends the handler's backend, as a failover does; the service roles may not, so this needs PG_ADMIN_URL
      const admin = process.env.PG_ADMIN_URL ?? ''
      before(function () { if (!admin) this.skip() })
      beforeEach(() => { process.env.PG_QUEUE_HANDBACK_BASE_S = '0.01' })
      afterEach(() => { delete process.env.PG_QUEUE_HANDBACK_BASE_S; delete process.env.PG_QUEUE_HANDBACK_LIMIT })

      const cutting = (cuts: number, runs: { n: number }) => async () => {
        runs.n++
        await ensurePgRuntime().withUow({ preOrg: true }, async (tx) => {
          const pid = (await tx.query<{ pid: number }>('/* pipeshub:test.pid */ SELECT pg_backend_pid() AS pid')).rows[0]!.pid
          if (runs.n <= cuts) {
            const c = new Client({ connectionString: admin })
            await c.connect()
            try { await c.query('SELECT pg_terminate_backend($1)', [pid]) } finally { await c.end() }
          }
          await tx.query('/* pipeshub:test.after */ SELECT 1')
        })
      }
      const status = async (group: string, t: string) => (await ensurePgRuntime().withUow({ preOrg: true }, (tx) =>
        tx.query<{ status: string }>('/* pipeshub:test.status */ SELECT status FROM platform.queue_deliveries WHERE group_id = $1 AND topic = $2', [group, t]),
      )).rows.map((r) => r.status)

      it('does not dead-letter the event when the cuts outnumber MAX_DELIVERY_ATTEMPTS, and handles it once the database answers', async () => {
        const t = topic()
        const runs = { n: 0 }
        await consume('cut', t, cutting(5, runs))
        await new Producer(logger).publish(t, msg(1))
        await until(() => runs.n === 6)
        await sleep(500)
        expect(await status('cut', t)).to.deep.equal([])   // acked
      })

      it('still dead-letters it when the database never answers, once the hand-backs pass PG_QUEUE_HANDBACK_LIMIT', async () => {
        process.env.PG_QUEUE_HANDBACK_LIMIT = '3'
        const t = topic()
        const runs = { n: 0 }
        await consume('gone', t, cutting(1000, runs))
        await new Producer(logger).publish(t, msg(1))
        const end = Date.now() + 20000
        while ((await status('gone', t))[0] !== 'dead' && Date.now() < end) await sleep(100)
        expect(await status('gone', t)).to.deep.equal(['dead'])
        expect(runs.n).to.equal(6)                          // three refunded hand-backs, then the three attempts
      })
    })

    it('shares one LISTEN connection among the store and every consumer', async () => {
      const t = topic()
      const store = new PostgresDistributedKeyValueStore<unknown>(SER, DE)
      await store.subscribeChanges(() => undefined)
      for (const g of ['x1', 'x2', 'x3']) await consume(g, t, async () => undefined)
      const n = await ensurePgRuntime().withUow({ preOrg: true }, (tx) =>
        tx.query<{ n: string }>("/* pipeshub:test.listenconns */ SELECT count(*)::text AS n FROM pg_stat_activity WHERE application_name = 'pipeshub-listen'"),
      )
      expect(n.rows[0]?.n).to.equal('1')                    // one store subscription, three consumers, two channels: one connection
      await store.disconnect()
    })

    it('MEM-V2-CIT-3b: dropIdleGroup drops one group of a topic with its deliveries, only once no consumer touched it', async () => {
      const t = topic()
      const idle = new Consumer({ groupId: 'idle', clientId: 'c1', claimMinIdleMs: 30000 }, logger)
      await idle.subscribe([t], true)
      await idle.disconnect()
      const kept: number[] = []
      await consume('kept', t, async (m) => { kept.push(m.value.payload.i) })
      await new Producer(logger).publish(t, msg(1))
      await until(() => kept.length === 1)
      // Read as the queue reads (its role), which a plain login cannot.
      const count = (sql: string, group: string) =>
        ensurePgRuntime().withUow({ preOrg: true, write: false }, async (tx) =>
          Number((await tx.query<{ n: string }>(sql, [t, group])).rows[0]!.n)) as Promise<number>
      const groupRows = (g: string) => count('SELECT count(*) AS n FROM platform.queue_groups WHERE topic = $1 AND group_id = $2', g)
      const deliveries = (g: string) => count('SELECT count(*) AS n FROM platform.queue_deliveries WHERE topic = $1 AND group_id = $2', g)
      try {
        expect(await deliveries('idle')).to.equal(1)
        // seen within the window: a process may still read it
        expect(await new PgQueueAdminService().dropIdleGroup('idle', t, 3600)).to.equal(false)
        expect(await groupRows('idle')).to.equal(1)
        expect(await new PgQueueAdminService().dropIdleGroup('idle', t, 0)).to.equal(true)
        expect([await groupRows('idle'), await deliveries('idle')]).to.deep.equal([0, 0])
        expect(await groupRows('kept')).to.equal(1)
      } finally {
        // nothing to close: the runtime's own pool
      }
    })

    it('removes a message by its id with the sweep of the last group that acknowledged it', async () => {
      const t = topic()
      const stored = () =>
        ensurePgRuntime().withUow({ preOrg: true, write: false }, async (tx) =>
          Number((await tx.query<{ n: string }>('SELECT count(*) AS n FROM platform.queue_messages WHERE topic = $1', [t])).rows[0]!.n)) as Promise<number>
      // a sweep that is due, and no search of the backlog, which would remove them too
      const sweep = (c: Consumer) =>
        (Object.assign(c, { lastSweep: 0, nextSearch: Infinity }) as unknown as { heartbeat: () => Promise<void> }).heartbeat()
      const acknowledged = (c: Consumer) => (c as unknown as { finished: string[] }).finished.length
      const late = new Consumer({ groupId: 'late', clientId: 'c1', claimMinIdleMs: 30000 }, logger)
      consumers.push(late)
      await late.subscribe([t], true)
      const first = await consume('first', t, async () => undefined)
      await new Producer(logger).publishBatch(t, [1, 2].map(msg))
      await until(() => acknowledged(first) === 2)
      await sweep(first)
      expect(await stored()).to.equal(2)
      await late.consume(async () => undefined)
      await until(() => acknowledged(late) === 2)
      // a sweep that fails leaves them to the next one
      const [id] = (late as unknown as { finished: string[] }).finished.splice(0, 1, 'no id')
      await sweep(late)
      expect([acknowledged(late), await stored()]).to.deep.equal([2, 2])
      Object.assign(late, { finished: (late as unknown as { finished: string[] }).finished.map((m) => (m === 'no id' ? id : m)) })
      await sweep(late)
      expect(await stored()).to.equal(0)
    })

    it('carries headers and lists its topics', async () => {
      const t = topic()
      let seen: Record<string, string> | undefined
      await consume('h', t, async (m: any) => { seen = m.headers })
      await new Producer(logger).publish(t, { ...msg(1), headers: { a: 'b' } })
      await until(() => seen !== undefined)
      expect(seen).to.deep.equal({ a: 'b' })
      expect(await new PgQueueAdminService().listTopics()).to.include(t)
    })
  })
})
