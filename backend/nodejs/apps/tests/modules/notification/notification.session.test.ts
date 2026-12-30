import 'reflect-metadata'
import { createFakeRedisProvider } from '../../helpers/fake-redis-provider'
import { expect } from 'chai'
import http from 'http'
import sinon from 'sinon'
import {
  NotificationService,
  SESSION_RECHECK_INTERVAL_MS,
} from '../../../src/modules/notification/service/notification.service'

// A socket accepted before the session behind it ended must not keep delivering that person's notifications.

const START = 1_700_000_000_000

function fakeSocket(over: Record<string, unknown> = {}) {
  return {
    data: { userId: 'u1', orgId: 'o1', sessionStart: START, email: 'a@x.test', ...over },
    emit: sinon.stub(),
    disconnect: sinon.stub(),
  }
}

describe('notification sockets and sessions that end', () => {
  let clock: sinon.SinonFakeTimers
  let service: NotificationService
  let server: http.Server
  let sockets: Map<string, ReturnType<typeof fakeSocket>>
  let refusals: sinon.SinonStub
  let savedMode: string | undefined

  beforeEach(() => {
    // One process, no Redis server: the socket server needs no pub/sub adapter, whatever mode the environment names.
    savedMode = process.env.REDIS_MODE
    process.env.REDIS_MODE = 'postgres'
    clock = sinon.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout'] })
    // the Redis provider is the second argument where the service takes one
    service = Reflect.construct(NotificationService, [{ verifyToken: sinon.stub() }, createFakeRedisProvider()]) as NotificationService
    server = http.createServer()
    service.initialize(server)
    sockets = new Map()
    ;(service as any).io.sockets.sockets = sockets
    refusals = sinon.stub()
    ;(service as any).sessionRefusals = refusals
  })

  afterEach(async () => {
    service.shutdown()
    if (savedMode === undefined) delete process.env.REDIS_MODE
    else process.env.REDIS_MODE = savedMode
    clock.restore()
    sinon.restore()
  })

  it('disconnects, after telling it, only the socket whose session has ended', async () => {
    const ended = fakeSocket({ userId: 'u1' })
    const live = fakeSocket({ userId: 'u2' })
    sockets.set('a', ended)
    sockets.set('b', live)
    refusals.resolves(['Session expired, please login again', null])

    await service.recheckSessions()

    expect(
      ended.emit.calledOnceWith('force_logout', { reason: 'session_ended', message: 'Session expired, please login again' }),
    ).to.equal(true)
    expect(ended.disconnect.calledOnceWith(true)).to.equal(true)
    expect(live.emit.called).to.equal(false)
    expect(live.disconnect.called).to.equal(false)
  })

  it('judges each socket by the start of its own session, its user and its org', async () => {
    sockets.set('a', fakeSocket({ userId: 'u1', orgId: 'o1', sessionStart: 5 }))
    refusals.resolves([null])
    await service.recheckSessions()
    expect(refusals.firstCall.args[0]).to.deep.equal([{ userId: 'u1', orgId: 'o1', sst: 5, email: 'a@x.test' }])
  })

  it('re-checks by itself, within the interval, without being asked', async () => {
    const ended = fakeSocket()
    sockets.set('a', ended)
    refusals.resolves(['Session expired, please login again'])

    await clock.tickAsync(SESSION_RECHECK_INTERVAL_MS + 1)

    expect(refusals.called).to.equal(true)
    expect(ended.disconnect.calledOnceWith(true)).to.equal(true)
    expect(SESSION_RECHECK_INTERVAL_MS).to.be.at.most(30_000)
  })

  it('leaves a socket connected when the check cannot be made, and asks again next time', async () => {
    const socket = fakeSocket()
    sockets.set('a', socket)
    refusals.rejects(new Error('store down'))
    await service.recheckSessions()
    expect(socket.disconnect.called).to.equal(false)

    refusals.resolves(['Session expired, please login again'])
    await service.recheckSessions()
    expect(socket.disconnect.calledOnce).to.equal(true)
  })

  it('does not ask while an earlier pass is still running', async () => {
    sockets.set('a', fakeSocket())
    let release: (v: Array<string | null>) => void = () => undefined
    refusals.callsFake(() => new Promise((resolve) => (release = resolve)))
    const first = service.recheckSessions()
    await service.recheckSessions()
    expect(refusals.callCount).to.equal(1)
    release([null])
    await first
  })

  it('skips a socket that is already being refused, and does nothing with no sockets', async () => {
    await service.recheckSessions()
    expect(refusals.called).to.equal(false)
    sockets.set('a', fakeSocket({ forceLogoutReason: 'session_ended' }))
    await service.recheckSessions()
    expect(refusals.called).to.equal(false)
  })

  it('stops re-checking at shutdown', async () => {
    service.shutdown()
    sockets.set('a', fakeSocket())
    refusals.resolves([null])
    await clock.tickAsync(SESSION_RECHECK_INTERVAL_MS * 3)
    expect(refusals.called).to.equal(false)
  })
})
