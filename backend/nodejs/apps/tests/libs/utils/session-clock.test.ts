import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  ensureSessionClock,
  sessionEndNow,
  sessionNow,
  sessionStartAfter,
  signInStart,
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

  // One store clock and one instance, every wait in fake time. `before` and `after`: how long the store took to read its
  // time and how long the answer took to be seen, one entry per reading (the last one repeats).
  const stage = (skewMs: number, waits: Array<{ before: number; after: number }>): { store: () => number; asked: () => number } => {
    clock = sinon.useFakeTimers({ now: real + skewMs, toFake: ['Date', 'performance'] })
    const store = (): number => Date.now() - skewMs
    let asked = 0
    setSessionClockSource(async () => {
      const { before, after } = waits[Math.min(asked++, waits.length - 1)]!
      clock.tick(before)
      const now = store()
      clock.tick(after)
      return now
    })
    return { store, asked: () => asked }
  }

  for (const [what, before, after] of [
    ['read its time in the middle of the round trip', 50, 50],
    ['answered 2 s late and read its time last', 2000, 0],
    ['answered at once and was heard 2 s later', 0, 2000],
    ['took 3 s in all', 1000, 2000],
  ] as Array<[string, number, number]>) {
    it(`a start is never after the store's time and an ending never before it: the store ${what}`, async () => {
      for (const skew of [0, 3000, -3000]) {
        const { store } = stage(skew, [{ before, after }])
        await syncSessionClock()
        for (const later of [0, 700, 5000]) {
          clock.tick(later)
          expect(sessionNow(), `start, skew ${skew}`).to.be.at.most(store())
          expect(sessionEndNow(), `ending, skew ${skew}`).to.be.at.least(store())
        }
        clock.restore()
      }
    })
  }

  it('reads again after a slow reading, and uses the closest of three', async () => {
    const slowOnce = stage(0, [{ before: 700, after: 0 }, { before: 2, after: 2 }])
    await syncSessionClock()
    expect(slowOnce.asked()).to.equal(2)
    expect(sessionEndNow() - sessionNow()).to.be.at.most(10)
    clock.restore()

    const alwaysSlow = stage(0, [{ before: 500, after: 0 }, { before: 300, after: 0 }, { before: 400, after: 0 }])
    await syncSessionClock()
    expect(alwaysSlow.asked()).to.equal(3)
    expect(sessionEndNow() - sessionNow()).to.be.at.most(310) // the 300 ms one
    expect(sessionNow()).to.be.at.most(alwaysSlow.store())
  })

  for (const [answerMs, readings] of [[300, 3], [700, 2], [1200, 1], [1900, 1]] as Array<[number, number]>) {
    it(`a store that takes ${answerMs} ms to answer still starts a session: ${readings} reading(s)`, async () => {
      const { store, asked } = stage(0, [{ before: 0, after: answerMs }])
      const began = store()
      const start = await signInStart()
      expect(asked()).to.equal(readings)
      expect(start, 'not after the store\'s time').to.be.at.most(store())
      expect(start).to.be.at.least(began)
    })
  }

  it('a further reading that does not answer is given up on, and the first one serves', async () => {
    const fake = sinon.useFakeTimers({ now: real, toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] })
    try {
      let asked = 0
      setSessionClockSource(() => new Promise((resolve) => {
        if (asked++ === 0) setTimeout(() => resolve(real), 200)
      }))
      const waiting = signInStart()
      await fake.tickAsync(1_600)
      expect(await waiting).to.be.at.most(real + 1_600)
      expect(asked).to.equal(2)
    } finally {
      fake.restore()
    }
  })

  // The store read its time at once and the answer took `answerMs` to arrive: the clock is known to within that long.
  const answering = (answerMs: number): sinon.SinonFakeTimers => {
    clock = sinon.useFakeTimers({ now: real, toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] })
    setSessionClockSource(() => {
      const now = Date.now()
      return new Promise((resolve) => { setTimeout(() => resolve(now), answerMs) })
    })
    return clock
  }

  for (const answerMs of [0, 5, 80, 99]) {
    it(`a sign-in right after a sign-out begins after it, with the clock known to within ${answerMs} ms`, async () => {
      const fake = answering(answerMs)
      const read = syncSessionClock()
      await fake.tickAsync(answerMs)
      await read
      const signedOut = sessionEndNow()
      const signingIn = signInStart()
      await fake.tickAsync(200)
      const start = await signingIn
      expect(start, 'the sign-out does not end the session that follows it').to.be.greaterThan(signedOut)
      expect(start, "not after the store's time").to.be.at.most(Date.now())
    })
  }

  it("a sign-in's wait stays short when this instance's own clock is set back during it", async () => {
    const fake = answering(80)
    const read = syncSessionClock()
    await fake.tickAsync(80)
    await read
    const before = sessionNow()
    let start: number | undefined
    void signInStart().then((at) => { start = at })
    await fake.tickAsync(1)
    fake.setSystemTime(Date.now() - 60_000)
    await fake.tickAsync(300)
    expect(start, 'answered within its limit').to.not.equal(undefined)
    expect(start, 'not a minute back').to.be.at.least(before)
  })

  it('a sign-in does not wait out a clock that is known only roughly', async () => {
    const fake = answering(400)
    const read = syncSessionClock()
    await fake.tickAsync(2_000)
    await read
    const asked = Date.now()
    const start = await signInStart()
    expect(Date.now(), 'no time passed').to.equal(asked)
    expect(start).to.be.at.most(asked)
  })

  it('keeps the closer of two readings', async () => {
    const { store } = stage(0, [{ before: 2, after: 2 }, { before: 1000, after: 1000 }])
    await syncSessionClock()
    await syncSessionClock()
    expect(sessionEndNow() - sessionNow()).to.be.at.most(30)
    expect(sessionNow()).to.be.at.most(store())
    expect(sessionEndNow()).to.be.at.least(store())
  })

  it('takes the new reading when the store has another clock now', async () => {
    clock = sinon.useFakeTimers({ now: real, toFake: ['Date', 'performance'] })
    let store = real
    setSessionClockSource(async () => store)
    await syncSessionClock()
    store = real + 60_000
    await syncSessionClock()
    expect(sessionNow()).to.be.within(store - 2, store)
  })

  it('is read again after a step of the local wall clock', async () => {
    for (const step of [-60_000, 60_000]) {
      clock = sinon.useFakeTimers({ now: real, toFake: ['Date', 'performance'] })
      let store = real
      setSessionClockSource(async () => store)
      await ensureSessionClock()
      clock.setSystemTime(real + step)
      clock.tick(10)
      store += 10
      expect(sessionNow()).to.be.at.most(store)
      expect(sessionEndNow()).to.be.at.least(store)
      await ensureSessionClock()
      expect(sessionNow()).to.be.within(store - 2, store)
      expect(sessionEndNow()).to.be.within(store, store + 2)
      clock.restore()
    }
  })

  it('a new session starts after the last ending, without waiting longer than that', async () => {
    setSessionClockSource(async () => Date.now())
    await ensureSessionClock()
    const long = Date.now()
    expect(await sessionStartAfter(long - 60_000)).to.be.at.most(Date.now())
    expect(Date.now() - long).to.be.lessThan(100)
    const ended = sessionEndNow() + 150
    expect(await sessionStartAfter(ended)).to.be.greaterThan(ended)
    expect(Date.now() - ended).to.be.lessThan(1000)
  })

  it('answers 503 when the start would take too long', async () => {
    setSessionClockSource(async () => Date.now())
    const refused = await sessionStartAfter(Date.now() + 60_000).then(() => undefined, (e: unknown) => e)
    expect(refused).to.be.instanceOf(ServiceUnavailableError)
  }).timeout(6000)

  it('answers 503 when the lookup of the last ending takes longer than that, even if it answers later', async () => {
    setSessionClockSource(async () => Date.now())
    await ensureSessionClock()
    const asked = Date.now()
    const slow = new Promise<undefined>((resolve) => setTimeout(() => resolve(undefined), 3_000))
    const refused = await sessionStartAfter(slow).then(() => undefined, (e: unknown) => e)
    expect(refused).to.be.instanceOf(ServiceUnavailableError)
    expect(Date.now() - asked).to.be.within(1_900, 2_800)
  }).timeout(6000)

  it('a lookup that fails is raised as it is', async () => {
    setSessionClockSource(async () => Date.now())
    const refused = await sessionStartAfter(Promise.reject(new Error('no store'))).then(() => undefined, (e: unknown) => e)
    expect((refused as Error).message).to.equal('no store')
  })

  it('answers 503 when the clock is read too slowly, and that reading still serves the next sign-in', async () => {
    let asked = 0
    setSessionClockSource(() => new Promise((resolve) => {
      asked += 1
      setTimeout(() => resolve(Date.now()), asked === 1 ? 2_500 : 0)
    }))
    const refused = await sessionStartAfter(undefined).then(() => undefined, (e: unknown) => e)
    expect(refused).to.be.instanceOf(ServiceUnavailableError)
    expect(asked).to.equal(1)
    expect(await sessionStartAfter(undefined)).to.be.a('number')
    expect(asked).to.equal(1) // the same reading; none was started over
  }).timeout(6000)

  it('a store that does not answer is given up on: 503, and the next sign-in asks again', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      setSessionClockSource(() => new Promise<number>(() => undefined))
      const waiting = ensureSessionClock().then(() => undefined, (e: unknown) => e)
      await clock.tickAsync(5_000)
      expect(await waiting).to.be.instanceOf(ServiceUnavailableError)
    } finally {
      clock.restore()
    }
    setSessionClockSource(async () => Date.now())
    await ensureSessionClock()
  })
})
