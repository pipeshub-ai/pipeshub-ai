import 'reflect-metadata'
import { expect } from 'chai'
import http from 'http'
import sinon from 'sinon'
import type { AddressInfo } from 'net'
import {
  newReadable,
  readableRecordIds,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction'
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker'
import { DEFAULT_CHECK_TIMEOUT_MS } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

/**
 * The breaker around the viewer access check opens for a query service that is slow, never for a process too busy
 * to read the answers: a timeout counts against the service only when its request had time to be answered and the
 * event loop was not the delay. A read that times out either way still fails closed for its own rows.
 */

const VIEWER = { userId: 'cccccccccccccccccccccccc', orgId: 'bbbbbbbbbbbbbbbbbbbbbbbb' }
const DEADLINE_MS = 300

/** Keeps the event loop busy, as a burst of other reads' work does. */
const busyFor = (ms: number): void => {
  const until = Date.now() + ms
  while (Date.now() < until) {
    // The process's one thread is taken.
  }
}

interface QueryService {
  appConfig: any
  /** Resolves once a request asking about `id` has reached the service. */
  received: (id: string) => Promise<void>
  /** Every record id the service was asked about. */
  askedIds: () => string[]
  close: () => Promise<void>
}

/** A query service on a local port that answers each access check, every id readable, after `delayMs`. */
const queryService = async (delayMs: number): Promise<QueryService> => {
  const ids: string[] = []
  const waiting = new Map<string, () => void>()
  const held = new Set<NodeJS.Timeout>()
  const server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (chunk) => {
      body += String(chunk)
    })
    req.on('end', () => {
      const { recordIds = [] } = JSON.parse(body || '{}') as { recordIds?: string[] }
      for (const id of recordIds) {
        ids.push(id)
        waiting.get(id)?.()
      }
      const timer = setTimeout(() => {
        held.delete(timer)
        res.writeHead(200, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({ accessible: recordIds, accessibleUrls: [], unmatchedUrls: [], names: {}, deleted: [] }))
      }, delayMs)
      held.add(timer)
    })
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address() as AddressInfo
  registerAppUpstreams({ aiBackend: `http://127.0.0.1:${port}` })
  return {
    appConfig: {
      aiBackend: `http://127.0.0.1:${port}`,
      jwtSecret: 'test-jwt-secret',
      scopedJwtSecret: 'test-scoped-secret',
    },
    received: (id) =>
      ids.includes(id) ? Promise.resolve() : new Promise<void>((resolve) => waiting.set(id, resolve)),
    askedIds: () => [...ids],
    close: () =>
      new Promise<void>((resolve) => {
        for (const timer of held) clearTimeout(timer)
        server.closeAllConnections()
        server.close(() => resolve())
      }),
  }
}

describe('the access check breaker, a slow service and a busy process', () => {
  afterEach(() => registerUpstreams({}))
  let service: QueryService | undefined

  beforeEach(() => accessCheckBreakers.reset())
  afterEach(async () => {
    sinon.restore()
    await service?.close()
    service = undefined
    accessCheckBreakers.reset()
  })

  it('opens for a slow service: five reads that had time, on a free event loop, then the next asks nothing', async () => {
    service = await queryService(2_000)
    // The clock the breaker reads moves only when the test moves it, so each deadline timer fires on time: a free
    // event loop by construction. On the wall clock, a runner busy with other work could fire one 100 ms late,
    // and the breaker rightly took that read for a busy process and stayed shut.
    const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date', 'setTimeout', 'clearTimeout'] })
    for (let i = 0; i < 5; i++) {
      const reading = readableRecordIds(service.appConfig, VIEWER, [`r${i}`], [], undefined, DEADLINE_MS)
      // The service holds the request; the read's own abort (wall clock) settles it if it never gets there.
      await Promise.race([service.received(`r${i}`), reading])
      await clock.tickAsync(DEADLINE_MS)
      const read = await reading
      expect(read.failed, 'each read fails closed').to.equal(true)
      expect(read.ids.size).to.equal(0)
    }
    expect(accessCheckBreakers.for(VIEWER.orgId).isClosed(), 'five timeouts in a row open it').to.equal(false)

    const next = await readableRecordIds(service.appConfig, VIEWER, ['r9'], [], undefined, DEADLINE_MS)

    expect(next.failed).to.equal(true)
    expect(service.askedIds(), 'an open breaker asks nothing').to.not.include('r9')
  })

  it("opens only for the organization whose checks time out: another organization's reads are still asked", async () => {
    const slow = await queryService(2_000)
    service = slow
    const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date', 'setTimeout', 'clearTimeout'] })
    for (let i = 0; i < 5; i++) {
      const reading = readableRecordIds(slow.appConfig, VIEWER, [`r${i}`], [], undefined, DEADLINE_MS)
      await Promise.race([slow.received(`r${i}`), reading])
      await clock.tickAsync(DEADLINE_MS)
      expect((await reading).failed).to.equal(true)
    }
    clock.restore()
    await slow.close()
    const healthy = await queryService(0)
    service = healthy
    const OTHER = { userId: 'dddddddddddddddddddddddd', orgId: 'eeeeeeeeeeeeeeeeeeeeeeee' }

    const mine = await readableRecordIds(healthy.appConfig, VIEWER, ['a1'], [], undefined, DEADLINE_MS)
    // Time enough for a busy runner: an open breaker would fail this read at once, whatever its deadline.
    const theirs = await readableRecordIds(healthy.appConfig, OTHER, ['b1'], [], undefined, 8_000)

    expect(mine.failed, "the slow organization's read still fails closed").to.equal(true)
    expect(mine.ids.size).to.equal(0)
    expect(healthy.askedIds(), 'its open breaker asks nothing').to.not.include('a1')
    expect(theirs.failed, "another organization's read is not hidden by it").to.equal(false)
    expect([...theirs.ids]).to.deep.equal(['b1'])
    expect(accessCheckBreakers.for(OTHER.orgId).isClosed()).to.equal(true)
  })

  it('opens after five answers that the check is unavailable (503), as for five timeouts: the service ran out of its own budget', async () => {
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 503, data: {}, msg: '' } as any)
    const config = { aiBackend: 'http://127.0.0.1:1', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as any
    for (let i = 0; i < 5; i++) {
      const read = await readableRecordIds(config, VIEWER, [`u${i}`], [], undefined, DEADLINE_MS)
      expect(read.failed, 'each read fails closed').to.equal(true)
    }
    expect(accessCheckBreakers.for(VIEWER.orgId).isClosed(), 'five unavailable answers in a row open it').to.equal(false)
    const asked = execute.callCount

    expect((await readableRecordIds(config, VIEWER, ['u9'], [], undefined, DEADLINE_MS)).failed).to.equal(true)
    expect(execute.callCount, 'an open breaker asks nothing').to.equal(asked)
  })

  it("stays shut after 25 refusals of one reader (403) in a row: a reader's own state never closes the organization's checks", async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 403, data: {}, msg: '' } as any)
    const config = { aiBackend: 'http://127.0.0.1:1', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as any
    // More than the 20 checks the failure ratio needs, all inside its 10 s window.
    for (let i = 0; i < 25; i++) {
      expect((await readableRecordIds(config, VIEWER, [`f${i}`], [], undefined, DEADLINE_MS)).failed).to.equal(true)
    }
    expect(accessCheckBreakers.for(VIEWER.orgId).isClosed()).to.equal(true)
  })

  it("waits for a check the service answers inside its own 5 s budget, past the read's former 2.5 s", async () => {
    service = await queryService(3_000)
    const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date', 'setTimeout', 'clearTimeout'] })
    const reading = readableRecordIds(service.appConfig, VIEWER, ['r1'], [], undefined, DEFAULT_CHECK_TIMEOUT_MS)
    await Promise.race([service.received('r1'), reading])
    await clock.tickAsync(3_000)
    const read = await reading

    expect(DEFAULT_CHECK_TIMEOUT_MS, "longer than the service's own budget").to.be.greaterThan(5_000)
    expect(read.failed, 'answered in time: nothing hidden as unconfirmed').to.equal(false)
    expect([...read.ids]).to.deep.equal(['r1'])
  })

  it('stays shut when a busy event loop, not a healthy service, kept a burst of reads past their deadline', async () => {
    const healthy = await queryService(0)
    service = healthy
    const burst = Array.from({ length: 8 }, (_, i) =>
      readableRecordIds(healthy.appConfig, VIEWER, [`r${i}`], [], undefined, DEADLINE_MS),
    )
    busyFor(DEADLINE_MS + 500)
    const reads = await Promise.all(burst)
    expect(
      reads.map((read) => read.failed),
      'each read past its deadline fails closed for its own rows',
    ).to.deep.equal(Array<boolean>(8).fill(true))
    expect(reads.every((read) => read.ids.size === 0)).to.equal(true)

    const next = await readableRecordIds(healthy.appConfig, VIEWER, ['r9'], [], undefined, DEADLINE_MS)

    expect(next.failed, 'the next read asks, and the service answers').to.equal(false)
    expect(next.ids.has('r9')).to.equal(true)
  })

  it('stays shut when reads reached their check with too little of their deadline left', async () => {
    service = await queryService(2_000)
    for (let i = 0; i < 6; i++) {
      const known = newReadable()
      known.deadline = Date.now() + 200
      const read = await readableRecordIds(service.appConfig, VIEWER, [`r${i}`], [], known, DEADLINE_MS)
      expect(read.failed, 'each read fails closed').to.equal(true)
    }

    expect(accessCheckBreakers.for(VIEWER.orgId).allow()?.probe, 'shut: the next check goes out as usual').to.equal(false)
  })
})
