import { expect } from 'chai'
import sinon from 'sinon'
import type { DocumentRepository } from '../../../../src/libs/repositories/document'
import { NotFoundError } from '../../../../src/libs/errors/http.errors'
import { END_BUDGET_MS, withWriteWindow, writeWindowHooks, writeWindowMs } from '../../../../src/modules/storage/controllers/storage.write-window'
import { Logger } from '../../../../src/libs/services/logger.service'
import { captureLogRecords, inRequestContext, newRequestId, recordsOf } from '../../../helpers/log-capture'

const doc = { _id: 'd1', orgId: 'o1' }
const wait = (ms: number) => new Promise((r) => setTimeout(r, ms))

function fakeRepo(over: Partial<Record<keyof DocumentRepository, (...a: any[]) => Promise<any>>> = {}) {
  const calls: string[] = []
  const rec = (name: string, fn: (...a: any[]) => Promise<any>) => async (...a: any[]) => {
    calls.push(name)
    return fn(...a)
  }
  const repo = {
    beginWrite: rec('begin', over.beginWrite ?? (async () => ({ writeSeq: 1 }))),
    renewWrite: rec('renew', over.renewWrite ?? (async () => undefined)),
    endWrite: rec('end', over.endWrite ?? (async () => undefined)),
  } as unknown as DocumentRepository
  return { repo, calls }
}

describe('withWriteWindow', () => {
  const saved = process.env.STORAGE_WRITE_WINDOW_MS
  afterEach(() => {
    sinon.restore()
    writeWindowHooks.repo = undefined
    writeWindowHooks.heartbeat = 'auto'
    writeWindowHooks.onBegin = undefined
    if (saved === undefined) delete process.env.STORAGE_WRITE_WINDOW_MS
    else process.env.STORAGE_WRITE_WINDOW_MS = saved
  })

  it('U1: begin, then the write, then end', async () => {
    const { repo, calls } = fakeRepo()
    writeWindowHooks.repo = () => repo
    const out = await withWriteWindow(doc, async () => {
      calls.push('write')
      return 7
    })
    expect(out).to.equal(7)
    expect(calls).to.deep.equal(['begin', 'write', 'end'])
  })

  it('U2: end runs when the write throws, and the original error survives an end that also fails', async () => {
    const { repo, calls } = fakeRepo({ endWrite: async () => { throw new Error('end down') } })
    writeWindowHooks.repo = () => repo
    let err: unknown
    try { await withWriteWindow(doc, async () => { throw new Error('write broke') }) } catch (e) { err = e }
    expect((err as Error).message).to.equal('write broke')
    expect(calls.filter((c) => c === 'end')).to.have.length(2) // two attempts
  })

  it('U3: a row that is gone fails before any byte', async () => {
    const { repo, calls } = fakeRepo({ beginWrite: async () => null })
    writeWindowHooks.repo = () => repo
    let wrote = false
    let err: unknown
    try { await withWriteWindow(doc, async () => { wrote = true }) } catch (e) { err = e }
    expect(err).to.be.instanceOf(NotFoundError)
    expect(wrote).to.equal(false)
    expect(calls).to.deep.equal(['begin'])
  })

  it('U4: a begin that fails (busy, clock down) writes nothing and ends nothing', async () => {
    const { repo, calls } = fakeRepo({ beginWrite: async () => { throw new Error('busy') } })
    writeWindowHooks.repo = () => repo
    let wrote = false
    try { await withWriteWindow(doc, async () => { wrote = true }) } catch { /* expected */ }
    expect(wrote).to.equal(false)
    expect(calls).to.deep.equal(['begin'])
  })

  it('U5: an end that stalls does not hold a successful response past the budget, and does not change the outcome', async () => {
    const { repo } = fakeRepo({ endWrite: () => new Promise(() => undefined) })
    writeWindowHooks.repo = () => repo
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    try {
      let answered = false
      const out = withWriteWindow(doc, async () => 'ok').then((v) => { answered = true; return v })
      await clock.tickAsync(END_BUDGET_MS - 1)
      expect(answered, 'answered before the end budget ran out').to.equal(false)
      await clock.tickAsync(1)
      expect(answered, 'answered once the end budget ran out').to.equal(true)
      expect(await out).to.equal('ok')
    } finally {
      clock.restore()
    }
  })

  it('U5b: an end that finishes after the budget is logged as late, not as a failure; one that fails then is a failure', async () => {
    const error = sinon.stub(Logger.prototype, 'error')
    const warn = sinon.stub(Logger.prototype, 'warn')
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    try {
      for (const outcome of ['ends', 'fails'] as const) {
        error.resetHistory()
        warn.resetHistory()
        const { repo } = fakeRepo({
          endWrite: () => new Promise((resolve, reject) => {
            setTimeout(() => (outcome === 'ends' ? resolve(undefined) : reject(new Error('end down'))), END_BUDGET_MS + 500)
          }),
        })
        writeWindowHooks.repo = () => repo
        const out = withWriteWindow(doc, async () => 'ok')
        await clock.tickAsync(END_BUDGET_MS)
        expect(await out).to.equal('ok')
        expect(error.called, 'nothing has failed yet').to.equal(false)
        await clock.tickAsync(END_BUDGET_MS * 2 + 1000)            // both attempts settle
        const ended = warn.getCalls().filter((c) => c.args[0] === 'A write window ended after the response')
        const failed = error.getCalls().filter((c) => c.args[0] === 'Could not end a write window')
        expect([ended.length, failed.length], outcome).to.deep.equal(outcome === 'ends' ? [1, 0] : [0, 1])
      }
    } finally {
      clock.restore()
    }
  })

  it('U5c: an end still unsettled when the token expires is logged once, as not finished, then; one that settles before leaves no timer', async () => {
    process.env.STORAGE_WRITE_WINDOW_MS = '10000'
    writeWindowHooks.heartbeat = 'manual'
    const records = captureLogRecords()
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    const scenario = (endWrite: () => Promise<void>, ticks: number[], writeMs = 0) => {
      const requestId = newRequestId('ww')
      return inRequestContext(requestId, async () => {
        const { repo } = fakeRepo({ endWrite })
        writeWindowHooks.repo = () => repo
        const out = withWriteWindow(doc, () => new Promise<string>((r) => setTimeout(() => r('ok'), writeMs)))
        await clock.tickAsync(writeMs + END_BUDGET_MS)
        expect(await out).to.equal('ok')
        for (const t of ticks) await clock.tickAsync(t)
        const mine = recordsOf(records, requestId)
        return {
          hung: mine.filter((r) => r.message === 'A write window did not finish ending'),
          late: mine.filter((r) => r.message === 'A write window ended after the response'),
        }
      })
    }
    try {
      // Never settles: logged once, when the token expires (10 s after begin, 8 s after the budget).
      let got = await scenario(() => new Promise(() => undefined), [10000 * 3])
      expect(got.hung).to.have.length(1)
      expect(got.hung[0]!.metadata).to.deep.include({ documentId: 'd1', elapsedMs: 10000 - END_BUDGET_MS })
      expect(got.late).to.have.length(0)
      expect(clock.countTimers()).to.equal(0)

      // Settles after the token expired (11 s): the expiry still logged it, then the late end.
      got = await scenario(() => new Promise((r) => setTimeout(r, 11000)), [10000 * 2])
      expect([got.hung.length, got.late.length]).to.deep.equal([1, 1])

      // Settles before the token expires: no timer left, no ERROR.
      got = await scenario(() => new Promise((r) => setTimeout(r, END_BUDGET_MS + 500)), [600, 10000 * 2])
      expect([got.hung.length, got.late.length]).to.deep.equal([0, 1])
      expect(clock.countTimers()).to.equal(0)

      // A renew moves the expiry: a 7 s write renews at 3333 and 6666 ms, so the hung end is logged at 16666 ms.
      writeWindowHooks.heartbeat = 'auto'
      got = await scenario(() => new Promise(() => undefined), [10000 * 3], 7000)
      expect(got.hung).to.have.length(1)
      expect(got.hung[0]!.metadata).to.deep.include({ elapsedMs: 6666 + 10000 - 7000 - END_BUDGET_MS })
    } finally {
      clock.restore()
    }
  })

  it('U6: an end whose first attempt fails is retried once and the write still succeeds', async () => {
    let n = 0
    const { repo, calls } = fakeRepo({ endWrite: async () => { if (++n === 1) throw new Error('blip') } })
    writeWindowHooks.repo = () => repo
    expect(await withWriteWindow(doc, async () => 'ok')).to.equal('ok')
    expect(calls.filter((c) => c === 'end')).to.have.length(2)
  })

  it('U7: the heartbeat renews the token while the write runs and stops after it; a failing renew never fails the write', async () => {
    process.env.STORAGE_WRITE_WINDOW_MS = '90'
    let renews = 0
    const { repo } = fakeRepo({ renewWrite: async () => { renews++; throw new Error('db blip') } })
    writeWindowHooks.repo = () => repo
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    try {
      const out = withWriteWindow(doc, async () => { await wait(200); return 'ok' })
      await clock.tickAsync(200)
      expect(await out).to.equal('ok')
      const during = renews
      expect(during).to.be.greaterThan(2)
      await clock.tickAsync(120)
      expect(renews).to.equal(during)
    } finally {
      clock.restore()
    }
  })

  it('manual heartbeat mode never renews by itself and announces the token', async () => {
    process.env.STORAGE_WRITE_WINDOW_MS = '60'
    writeWindowHooks.heartbeat = 'manual'
    let seen: string | undefined
    writeWindowHooks.onBegin = (i) => { seen = i.token }
    const { repo, calls } = fakeRepo()
    writeWindowHooks.repo = () => repo
    await withWriteWindow(doc, async () => { await wait(150) })
    expect(calls).to.not.include('renew')
    expect(seen).to.match(/^[0-9a-f]{32}$/)
  })

  it('the window defaults to five minutes and reads STORAGE_WRITE_WINDOW_MS', () => {
    delete process.env.STORAGE_WRITE_WINDOW_MS
    expect(writeWindowMs()).to.equal(300000)
    process.env.STORAGE_WRITE_WINDOW_MS = '1500'
    expect(writeWindowMs()).to.equal(1500)
    process.env.STORAGE_WRITE_WINDOW_MS = 'soon'
    expect(writeWindowMs()).to.equal(300000)
  })
})
