import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Queue, Worker } from 'bullmq'
import { Logger } from '../../../../src/libs/services/logger.service'
import { ConnectorScheduleSweepService } from '../../../../src/modules/crawling_manager/services/connector_schedule_sweep'
import { crawlingRedisProvider } from '../../../../src/modules/crawling_manager/services/crawling_queue'
import * as scheduledConnectorsClient from '../../../../src/modules/crawling_manager/utils/scheduled_connectors_client'
import { ScheduledConnectorRecord } from '../../../../src/modules/crawling_manager/utils/scheduled_connectors_client'
import { buildCrawlingScheduleFromSync } from '../../../../src/modules/crawling_manager/utils/schedule_config_mapper'
import { FakeQueueStore, REDIS_CONFIG, schedulerOver } from '../fake-crawling-queue'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'

const DAY = 1440

const listed = (items: ScheduledConnectorRecord[], partial = false) => ({
  items,
  partial,
})

const record = (
  connectorId: string,
  intervalMinutes: number | undefined = DAY,
  orgId = 'org-a',
): ScheduledConnectorRecord => ({
  connectorId,
  type: 'Web',
  orgId,
  ownerUserId: 'user-1',
  isActive: true,
  sync: { selectedStrategy: 'SCHEDULED', scheduledConfig: { intervalMinutes, timezone: 'UTC' } },
})

describe('ConnectorScheduleSweepService', () => {
  let store: FakeQueueStore
  let scheduler: ReturnType<typeof schedulerOver>['service']
  let sweeper: ConnectorScheduleSweepService
  let fetchAll: sinon.SinonStub

  const schedulesFor = (connectorId: string) => {
    const name = scheduler.jobNameFor('Web', connectorId)
    return [...store.repeatables.values()].filter((r) => r.name === name)
  }

  // Seeds BullMQ the way a successful in-request reconcile would have.
  const seed = async (...records: ScheduledConnectorRecord[]) => {
    fetchAll.resolves(listed(records))
    await sweeper.sweep()
  }

  beforeEach(() => {
    store = new FakeQueueStore()
    scheduler = schedulerOver(store).service
    sweeper = new ConnectorScheduleSweepService(scheduler, {} as any, REDIS_CONFIG as any)
    fetchAll = sinon.stub(scheduledConnectorsClient, 'fetchAllScheduledConnectors')
  })

  afterEach(() => {
    sinon.restore()
    delete process.env.CONNECTOR_SCHEDULE_SWEEP_INTERVAL_MINUTES
  })

  it('recreates a missing schedule for an active scheduled connector', async () => {
    fetchAll.resolves(listed([record('c1', DAY, 'org-b')]))

    const summary = await sweeper.sweep()

    expect(summary.repaired).to.equal(1)
    const [schedule] = schedulesFor('c1')
    expect(schedule!.every).to.equal(String(DAY * 60_000))
    const run = store.pending().find((j) => j.opts.repeatJobKey === schedule!.key)
    expect(run?.data.orgId).to.equal('org-b')
  })

  it('leaves a paused connector paused, also after a restart', async () => {
    await seed(record('c1'))
    await scheduler.pauseJob('Web', 'c1', 'org-a')
    const restarted = schedulerOver(store).service

    const summary = await new ConnectorScheduleSweepService(restarted, {} as any, REDIS_CONFIG as any).sweep()

    expect(summary.repaired).to.equal(0)
    expect(schedulesFor('c1')).to.have.length(0)
    await restarted.resumeJob('Web', 'c1', 'org-a')
    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('leaves a schedule that already matches alone', async () => {
    await seed(record('c1'))
    const upsert = sinon.spy(scheduler, 'upsertRepeatingSchedule')

    const summary = await sweeper.sweep()

    expect(upsert.called).to.be.false
    expect(summary.repaired).to.equal(0)
    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('replaces a schedule whose interval no longer matches the config', async () => {
    await seed(record('c1', 5))
    fetchAll.resolves(listed([record('c1', DAY)]))

    const summary = await sweeper.sweep()

    expect(summary.driftFixed).to.equal(1)
    expect(schedulesFor('c1').map((r) => r.every)).to.deep.equal([String(DAY * 60_000)])
  })

  it('keeps a stale schedule when the replacement cannot be added', async () => {
    await seed(record('c1', 5))
    sinon.stub(scheduler, 'upsertRepeatingSchedule').rejects(new Error('redis hiccup'))
    fetchAll.resolves(listed([record('c1', DAY)]))

    const summary = await sweeper.sweep()

    expect(summary.errors).to.equal(1)
    expect(summary.driftFixed).to.equal(0)
    expect(schedulesFor('c1').map((r) => r.every)).to.deep.equal([String(5 * 60_000)])
  })

  it('removes a schedule whose connector is no longer active and scheduled', async () => {
    await seed(record('c1'), record('c2'))
    fetchAll.resolves(listed([record('c2')]))

    const summary = await sweeper.sweep()

    expect(summary.orphansRemoved).to.equal(1)
    expect(schedulesFor('c1')).to.be.empty
    expect(schedulesFor('c2')).to.have.length(1)
  })

  it('changes nothing when the connector list cannot be fetched', async () => {
    await seed(record('c1'))
    fetchAll.rejects(new Error('connector service down'))

    const summary = await sweeper.sweep()

    expect(summary.aborted).to.be.true
    expect(schedulesFor('c1')).to.have.length(1)
  })

  describe('the level of the aborted line', () => {
    const abortedLines = async (error: Error) => {
      fetchAll.rejects(error)
      const records = captureLogRecords()
      const requestId = newRequestId('sweep')

      const summary = await inRequestContext(requestId, () => sweeper.sweep())

      expect(summary.aborted).to.be.true
      return recordsOf(records, requestId).filter(
        (r) => r.message === 'Connector schedule sweep aborted; nothing changed',
      )
    }

    it('is a warning when the connector service refuses the connection', async () => {
      const refused = Object.assign(new Error('connect ECONNREFUSED 127.0.0.1:8088'), { code: 'ECONNREFUSED' })

      const lines = await abortedLines(Object.assign(new TypeError('fetch failed'), { cause: refused }))

      expect(lines).to.have.length(1)
      expect(lines[0]).to.include({ level: 'warning', error_class: 'unavailable' })
    })

    for (const status of [401, 403]) {
      it(`stays an error when the connector service refuses our own token (${status})`, async () => {
        const lines = await abortedLines(
          Object.assign(new Error(`Connector service returned non-2xx status ${status}`), { status }),
        )

        expect(lines).to.have.length(1)
        expect(lines[0]).to.include({ level: 'error', error_class: 'misconfigured' })
      })
    }

    it('stays an error when our own code failed', async () => {
      const lines = await abortedLines(new TypeError('x is not a function'))

      expect(lines).to.have.length(1)
      expect(lines[0]).to.include({ level: 'error', error_class: 'internal' })
    })
  })

  it('the startup sweep waits for the connector service instead of aborting', async () => {
    const clock = sinon.useFakeTimers()
    fetchAll.onCall(0).rejects(new Error('connect ECONNREFUSED'))
    fetchAll.onCall(1).rejects(new Error('connect ECONNREFUSED'))
    fetchAll.onCall(2).resolves(listed([record('c1')]))

    const done = (sweeper as any).runJob({ id: 'sweep-startup' })
    await clock.tickAsync(10_000)
    const summary = await done

    expect(fetchAll.callCount).to.equal(3)
    expect(summary.aborted).to.be.false
    expect(summary.repaired).to.equal(1)
    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('the startup sweep aborts once the connector service stays unreachable', async () => {
    const clock = sinon.useFakeTimers()
    await seed(record('c1'))
    fetchAll.resetHistory()
    fetchAll.rejects(new Error('connect ECONNREFUSED'))

    const done = (sweeper as any).runJob({ id: 'sweep-startup' })
    await clock.tickAsync(10 * 60_000)
    const summary = await done

    expect(fetchAll.callCount).to.equal(10)
    expect(summary.aborted).to.be.true
    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('recreates a schedule that disappeared while the startup run waited', async () => {
    const clock = sinon.useFakeTimers()
    await seed(record('c1'))
    fetchAll.resetHistory()
    fetchAll.onCall(0).rejects(new Error('connect ECONNREFUSED'))
    fetchAll.onCall(1).resolves(listed([record('c1')]))

    const done = (sweeper as any).runJob({ id: 'sweep-startup' })
    await clock.tickAsync(0)
    // the schedule store is emptied during the wait (for example a Redis flush)
    store.repeatables.clear()
    store.jobs.clear()
    await clock.tickAsync(10_000)
    const summary = await done

    expect(fetchAll.callCount).to.equal(2)
    expect(summary.repaired).to.equal(1)
    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('closing the service ends the startup wait at once and changes nothing', async () => {
    const clock = sinon.useFakeTimers()
    await seed(record('c1'))
    fetchAll.resetHistory()
    fetchAll.rejects(new Error('connect ECONNREFUSED'))

    let summary: any
    const done = (sweeper as any).runJob({ id: 'sweep-startup' }).then((s: any) => { summary = s })
    await clock.tickAsync(0)
    await sweeper.close()
    await clock.tickAsync(0)
    const settledOnClose = summary !== undefined
    await clock.tickAsync(10 * 60_000)
    await done

    expect(settledOnClose).to.be.true
    expect(fetchAll.callCount).to.equal(1)
    expect(summary.aborted).to.be.true
    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('a scheduled tick does not wait for the connector service', async () => {
    fetchAll.rejects(new Error('connect ECONNREFUSED'))

    const summary = await (sweeper as any).runJob({ id: 'repeat:sweep:1' })

    expect(fetchAll.callCount).to.equal(1)
    expect(summary.aborted).to.be.true
  })

  it('keeps existing schedules when the list comes back empty', async () => {
    await seed(record('c1'))
    fetchAll.resolves(listed([]))

    const summary = await sweeper.sweep()

    expect(summary.orphansRemoved).to.equal(0)
    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('never removes a schedule created while the sweep was fetching', async () => {
    await seed(record('c1'))
    fetchAll.callsFake(async () => {
      const late = record('late')
      await scheduler.scheduleJob(
        late.type,
        late.connectorId,
        buildCrawlingScheduleFromSync(late.sync, 'user-1')!,
        late.orgId,
        'user-1',
      )
      return listed([record('c1')])
    })

    await sweeper.sweep()

    expect(schedulesFor('late')).to.have.length(1)
  })

  it('keeps going when one connector fails', async () => {
    const upsert = scheduler.upsertRepeatingSchedule.bind(scheduler)
    sinon.stub(scheduler, 'upsertRepeatingSchedule').callsFake(async (connector, connectorId, ...rest) => {
      if (connectorId === 'c1') throw new Error('redis hiccup')
      return upsert(connector, connectorId, ...rest)
    })
    fetchAll.resolves(listed([record('c1'), record('c2')]))

    const summary = await sweeper.sweep()

    expect(summary.errors).to.equal(1)
    expect(summary.repaired).to.equal(1)
    expect(schedulesFor('c2')).to.have.length(1)
  })

  it('keeps the existing schedule of a connector with an invalid interval', async () => {
    await seed(record('c1'))
    fetchAll.resolves(listed([record('c1', undefined)]))

    await sweeper.sweep()

    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('repairs listed connectors but does not remove orphans when the list is partial', async () => {
    await seed(record('c1'), record('c2', 5))
    fetchAll.resolves(listed([record('c2', DAY)], true))

    const summary = await sweeper.sweep()

    expect(summary.driftFixed).to.equal(1)
    expect(summary.orphansRemoved).to.equal(0)
    expect(schedulesFor('c1')).to.have.length(1)
    expect(schedulesFor('c2').map((r) => r.every)).to.deep.equal([String(DAY * 60_000)])
  })

  it('leaves a cron schedule in place when removing interval orphans', async () => {
    await seed(record('c1'))
    store.repeatables.set('cron-key', {
      key: 'cron-key',
      name: scheduler.jobNameFor('Web', 'cron-1'),
      id: null,
      endDate: null,
      tz: 'UTC',
      pattern: '0 2 * * *',
      every: null,
      next: Date.now(),
    })
    fetchAll.resolves(listed([record('c1')]))

    const summary = await sweeper.sweep()

    expect(summary.orphansRemoved).to.equal(0)
    expect(store.repeatables.has('cron-key')).to.be.true
    expect(schedulesFor('c1')).to.have.length(1)
  })

  it('removes and counts a stale extra schedule next to a matching one', async () => {
    await seed(record('c1'))
    const [matching] = schedulesFor('c1')
    store.repeatables.set('stale-key', {
      ...matching!,
      key: 'stale-key',
      every: String(5 * 60_000),
    })
    fetchAll.resolves(listed([record('c1')]))

    const summary = await sweeper.sweep()

    expect(summary.driftFixed).to.equal(1)
    expect(schedulesFor('c1').map((r) => r.key)).to.deep.equal([matching!.key])
  })

  it('keeps the schedule of a listed connector that fails before its job name is built', async () => {
    await seed(record('c1'), record('c2'))
    fetchAll.resolves(listed([{ ...record('c1'), type: 123 as any }, record('c2')]))

    const summary = await sweeper.sweep()

    expect(summary.errors).to.equal(1)
    expect(summary.orphansRemoved).to.equal(0)
    expect(schedulesFor('c1')).to.have.length(1)
    expect(schedulesFor('c2')).to.have.length(1)
  })

  describe('schedules of deleted connectors', () => {
    const GONE = '11111111-2222-4333-8444-555555555555'
    const LIVE = '66666666-7777-4888-9999-aaaaaaaaaaaa'
    let fetchByIds: sinon.SinonStub

    const cron = (key: string, connectorId: string) => {
      store.repeatables.set(key, {
        key,
        name: scheduler.jobNameFor('Web', connectorId),
        id: null,
        endDate: null,
        tz: 'UTC',
        pattern: '0 2 * * *',
        every: null,
        next: Date.now(),
      })
    }
    const state = (connectorId: string, extra: Partial<ScheduledConnectorRecord>) => ({
      ...record(connectorId),
      ...extra,
    })

    beforeEach(() => {
      fetchByIds = sinon.stub(scheduledConnectorsClient, 'fetchScheduledConnectorsPage')
    })

    it('removes a cron schedule of a missing connector', async () => {
      await seed(record('c1'))
      cron('cron-gone', GONE)
      fetchByIds.resolves({ items: [{ connectorId: GONE, missing: true }], hasMore: false, partial: false })
      fetchAll.resolves(listed([record('c1')]))

      const summary = await sweeper.sweep()

      expect(fetchByIds.firstCall.args[2]).to.deep.equal([GONE])
      expect(summary.deletedRemoved).to.equal(1)
      expect(store.repeatables.has('cron-gone')).to.be.false
      expect(schedulesFor('c1')).to.have.length(1)
    })

    it('removes the schedule of a connector being deleted', async () => {
      await seed(record(GONE))
      fetchByIds.resolves({ items: [state(GONE, { deleting: true, isActive: false })], hasMore: false, partial: false })
      fetchAll.resolves(listed([], true))

      const summary = await sweeper.sweep()

      expect(summary.deletedRemoved).to.equal(1)
      expect(schedulesFor(GONE)).to.be.empty
    })

    it('keeps a schedule when the connector state is unreadable', async () => {
      cron('cron-live', LIVE)
      await seed(record(GONE))
      fetchByIds.resolves({ items: [state(GONE, { unreadable: true }), state(LIVE, { unreadable: true })], hasMore: false, partial: false })
      fetchAll.resolves(listed([record('c1')]))

      const summary = await sweeper.sweep()

      expect(summary.deletedRemoved).to.equal(0)
      expect(summary.orphansRemoved).to.equal(0)
      expect(schedulesFor(GONE)).to.have.length(1)
      expect(store.repeatables.has('cron-live')).to.be.true
    })

    it('keeps schedules when the lookup by id fails', async () => {
      cron('cron-gone', GONE)
      fetchByIds.rejects(new Error('connector service down'))
      fetchAll.resolves(listed([record('c1')]))

      const summary = await sweeper.sweep()

      expect(summary.errors).to.equal(1)
      expect(store.repeatables.has('cron-gone')).to.be.true
    })

    it('checks by id when the listing is empty or partial', async () => {
      await seed(record(GONE), record(LIVE))
      fetchByIds.resolves({ items: [state(GONE, { missing: true }), state(LIVE, {})], hasMore: false, partial: false })

      fetchAll.resolves(listed([]))
      const empty = await sweeper.sweep()
      expect(empty.deletedRemoved).to.equal(1)
      expect(empty.orphansRemoved).to.equal(0)
      expect(schedulesFor(GONE)).to.be.empty
      expect(schedulesFor(LIVE)).to.have.length(1)

      await seed(record(GONE), record(LIVE))
      fetchAll.resolves(listed([], true))
      const partial = await sweeper.sweep()
      expect(partial.deletedRemoved).to.equal(1)
      expect(schedulesFor(GONE)).to.be.empty
      expect(schedulesFor(LIVE)).to.have.length(1)
    })

    it('keeps a cron schedule of a connector that still exists', async () => {
      cron('cron-live', LIVE)
      fetchByIds.resolves({ items: [state(LIVE, { isActive: false })], hasMore: false, partial: false })
      fetchAll.resolves(listed([record('c1')]))

      const summary = await sweeper.sweep()

      expect(summary.deletedRemoved).to.equal(0)
      expect(store.repeatables.has('cron-live')).to.be.true
    })

    it('keeps names without a uuid suffix out of the lookup', async () => {
      cron('cron-plain', 'not-a-uuid')
      fetchAll.resolves(listed([], true))

      const summary = await sweeper.sweep()

      expect(fetchByIds.called).to.be.false
      expect(summary.deletedRemoved).to.equal(0)
      expect(store.repeatables.has('cron-plain')).to.be.true
    })
  })

  it('does not start when the interval is 0', async () => {
    process.env.CONNECTOR_SCHEDULE_SWEEP_INTERVAL_MINUTES = '0'

    await sweeper.start()

    expect((sweeper as any).queue).to.be.null
    expect((sweeper as any).worker).to.be.null
  })

  const refused = new Error('connect ECONNREFUSED')

  /** The sweep started on fake Redis clients, with the lines its queue or worker listener writes from here on. */
  const startedOnRedis = async (source: 'queue' | 'worker') => {
    sinon.stub(Queue.prototype, 'upsertJobScheduler').resolves()
    sinon.stub(Queue.prototype, 'add').resolves()
    sinon.stub(Worker.prototype, 'run').resolves()
    const createClient = sinon.spy(crawlingRedisProvider(REDIS_CONFIG as any), 'createClient')
    const clock = sinon.useFakeTimers({ toFake: ['Date'] })
    const lines: { level: string; meta: any }[] = []
    for (const level of ['warn', 'error'] as const) {
      sinon.stub(Logger.prototype, level).callsFake((message: string, meta?: any) => {
        if (message === `Connector schedule sweep ${source} error`) lines.push({ level, meta })
      })
    }
    await sweeper.start()
    const emitter = (sweeper as any)[source]
    const client = createClient.returnValues[source === 'queue' ? 0 : 1] as any
    // The fake client cannot answer BullMQ's own set-up; a quiet spell ends whatever that reported.
    await new Promise((resolve) => setImmediate(resolve))
    clock.tick(60_000)
    lines.length = 0
    const failFor = (ms: number) => {
      for (let t = 0; t < ms; t += 2_000) {
        emitter.emit('error', refused)
        clock.tick(2_000)
      }
    }
    return { clock, lines, emitter, client, failFor }
  }

  it('logs every next run the worker could not schedule at ERROR, also during a Redis outage', async () => {
    const { lines, emitter, failFor } = await startedOnRedis('worker')
    const notScheduled = new Error(
      'Failed to add repeatable job for next iteration: connect ECONNREFUSED',
    )

    failFor(4_000)
    emitter.emit('error', notScheduled)
    failFor(4_000)

    expect(lines).to.deep.equal([
      { level: 'warn', meta: { error: refused } },
      { level: 'error', meta: { error: notScheduled } },
    ])
  })

  for (const source of ['queue', 'worker'] as const) {
    it(`logs an outage of the ${source} soon after its client was ready again as a new one`, async () => {
      const { lines, client, failFor } = await startedOnRedis(source)

      failFor(40_000)
      expect(lines.map((l) => l.level)).to.deep.equal(['warn', 'error'])

      client.emit('ready')
      failFor(40_000)
      expect(lines.map((l) => l.level)).to.deep.equal(['warn', 'error', 'warn', 'error'])
    })

    it(`logs a Redis outage seen by the ${source} once at WARN, and once at ERROR when it lasts`, async () => {
      const { clock, lines, failFor } = await startedOnRedis(source)

      failFor(10_000)
      expect(lines).to.deep.equal([{ level: 'warn', meta: { error: refused } }])

      failFor(60_000)
      expect(lines.map((l) => l.level)).to.deep.equal(['warn', 'error'])

      clock.tick(60_000)
      failFor(10_000)
      expect(lines.map((l) => l.level)).to.deep.equal(['warn', 'error', 'warn'])
    })
  }
})
