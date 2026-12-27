import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  ensureSessionClock,
  sessionNow,
  setSessionClockSource,
  syncSessionClock,
} from '../../../src/libs/utils/session-clock'
import { ServiceUnavailableError } from '../../../src/libs/errors/http.errors'
import { AuthTokenService } from '../../../src/libs/services/authtoken.service'

// A session starts on one API instance and may end on another. Both are timed by the document store's clock, each
// instance measuring its own offset to it, so two instances whose own clocks are seconds apart still agree.

describe('the shared session clock', () => {
  const real = 1_800_000_000_000
  let clock: sinon.SinonFakeTimers

  afterEach(() => {
    clock?.restore()
    setSessionClockSource(async () => Date.now())
  })

  it('is the local clock plus the measured offset to the store', async () => {
    clock = sinon.useFakeTimers({ now: real + 3000, toFake: ['Date'] }) // this instance is 3 s ahead
    setSessionClockSource(async () => real)
    await ensureSessionClock()
    expect(sessionNow()).to.be.within(real - 5, real + 5)
  })

  it('two instances with clocks 3 s apart stamp times that agree with each other, in both directions', async () => {
    const store = 1_800_000_000_000
    const stamps: number[] = []
    for (const skew of [3000, -3000, 0]) {
      clock = sinon.useFakeTimers({ now: store + skew, toFake: ['Date'] })
      setSessionClockSource(async () => store)
      await ensureSessionClock()
      stamps.push(sessionNow())
      clock.restore()
    }
    const spread = Math.max(...stamps) - Math.min(...stamps)
    expect(spread, `stamps ${stamps.join(', ')}`).to.be.lessThan(10)
  })

  it('a sign-out recorded by a slower instance is not behind a session another instance began just before it', async () => {
    const store = 1_800_000_000_000
    clock = sinon.useFakeTimers({ now: store + 3000, toFake: ['Date'] }) // the fast instance signs the person in
    setSessionClockSource(async () => store)
    await ensureSessionClock()
    const sst = sessionNow()
    clock.restore()

    clock = sinon.useFakeTimers({ now: store + 5 - 3000, toFake: ['Date'] }) // 5 ms later, the slow one records the sign-out
    setSessionClockSource(async () => store + 5)
    await ensureSessionClock()
    const logout = sessionNow()
    expect(logout, 'a sign-out must be at or after the start it ends').to.be.at.least(sst)
  })

  it('keeps the last offset when the store cannot be read, and never throws', async () => {
    const store = 1_800_000_000_000
    clock = sinon.useFakeTimers({ now: store + 2000, toFake: ['Date'] })
    let answer: () => number = () => store
    setSessionClockSource(async () => answer())
    await syncSessionClock()
    const before = sessionNow()
    answer = () => { throw new Error('store down') }
    await syncSessionClock()
    expect(sessionNow()).to.be.within(before - 5, before + 5)
  })

  it('refuses to stamp a session with 503 until the shared clock has been read once, then serves it', async () => {
    let up = false
    setSessionClockSource(async () => {
      if (!up) throw new Error('store down')
      return Date.now()
    })
    const refused = await ensureSessionClock().then(() => undefined, (e: unknown) => e)
    expect(refused).to.be.instanceOf(ServiceUnavailableError)
    expect((refused as ServiceUnavailableError).statusCode).to.equal(503)
    up = true
    await ensureSessionClock()
  })

  it('keeps serving the last offset when a later read fails', async () => {
    let up = true
    setSessionClockSource(async () => {
      if (!up) throw new Error('store down')
      return Date.now()
    })
    await ensureSessionClock()
    up = false
    await syncSessionClock()
    await ensureSessionClock()
  })

  it('a token generateToken mints without its own session start is stamped on the shared clock', async () => {
    setSessionClockSource(async () => Date.now() + 60_000) // the store's clock is a minute ahead of this instance
    await syncSessionClock()
    const token = new AuthTokenService('a-session-secret-of-enough-length-0123', 'a-scoped-secret-of-enough-length-0123')
      .generateToken({ userId: 'u-1', orgId: 'o-1' } as never, 60)
    const { sst } = JSON.parse(Buffer.from(token.split('.')[1] ?? '', 'base64url').toString('utf8')) as { sst: number }
    expect(sst - Date.now()).to.be.within(59_000, 61_000)
  })

  it('ignores a store answer that is not a time', async () => {
    const store = 1_800_000_000_000
    clock = sinon.useFakeTimers({ now: store + 2000, toFake: ['Date'] })
    let answer: () => number = () => store
    setSessionClockSource(async () => answer())
    await syncSessionClock()
    const before = sessionNow()
    answer = () => Number.NaN
    await syncSessionClock()
    expect(sessionNow()).to.be.within(before - 5, before + 5)
  })

  it('measures at the middle of the round trip', async () => {
    const store = 1_800_000_000_000
    clock = sinon.useFakeTimers({ now: store, toFake: ['Date'] })
    setSessionClockSource(async () => {
      clock.tick(100) // the round trip takes 100 ms; the store read its time in the middle of it, at store + 50
      return store + 50
    })
    await syncSessionClock()
    expect(sessionNow()).to.be.within(store + 100 - 5, store + 100 + 5)
  })
})
