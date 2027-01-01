import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import http from 'node:http'
import jwt from 'jsonwebtoken'
import { Server } from 'socket.io'
import { NotificationService } from '../../../../src/modules/notification/service/notification.service'
import { Logger } from '../../../../src/libs/services/logger.service'
import { withCause } from '../../../../src/libs/errors/base.error'
import { UnauthorizedError } from '../../../../src/libs/errors/http.errors'
import { createFakeRedisProvider } from '../../../helpers/fake-redis-provider'

describe('NotificationService', () => {
  let service: NotificationService
  let mockAuthTokenService: any

  beforeEach(() => {
    mockAuthTokenService = {
      verifyToken: sinon.stub().resolves({ userId: 'user-1', orgId: 'org-1' }),
    }
    service = new NotificationService(mockAuthTokenService, createFakeRedisProvider())
  })

  afterEach(() => {
    try {
      if ((service as any).io) {
        service.shutdown()
      }
    } catch (_e) { /* ignore shutdown errors in tests */ }
    sinon.restore()
  })

  describe('handshake authentication', () => {
    it('logs a refused token once, with why, and refuses the socket with the same error', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn')
      const use = sinon.spy(Server.prototype, 'use')
      const expired = withCause(new UnauthorizedError('Invalid token'), new jwt.TokenExpiredError('jwt expired', new Date(0)))
      mockAuthTokenService.verifyToken = sinon.stub().rejects(expired)
      // Only the handshake is under test: the in-memory adapter instead of the Redis one.
      sinon.stub(service as any, 'redisAdapter').returns(undefined)
      service.initialize(http.createServer())
      const authenticate = use.firstCall.args[0] as (socket: unknown, next: (err?: Error) => void) => Promise<void>

      const refused = await new Promise<Error | undefined>((resolve) => {
        void authenticate({ handshake: { auth: { token: 'Bearer t' } }, data: {} }, resolve)
      })

      expect(refused).to.equal(expired)
      const lines = warn.getCalls().filter((call) => call.args[0] === 'socket.auth.rejected')
      expect(lines).to.have.length(1)
      expect(lines[0]!.args[1]).to.include({ outcome: 'failure', error_class: 'auth_expired', error: expired })
    })
  })

  describe('constructor', () => {
    it('should create instance', () => {
      expect(service).to.be.instanceOf(NotificationService)
    })

    it('should initialize with no connected users', () => {
      expect((service as any).connectedUsers.size).to.equal(0)
    })

    it('should initialize with empty notification queue', () => {
      expect((service as any).notificationQueue.size).to.equal(0)
    })

    it('should initialize with null io', () => {
      expect((service as any).io).to.be.null
    })

    it('should initialize with null queue processing interval', () => {
      expect((service as any).queueProcessingInterval).to.be.null
    })
  })

  describe('sendToUser', () => {
    it('should return false when io is not initialized', () => {
      const result = service.sendToUser('user-1', 'test-event', { data: 'test' })
      expect(result).to.be.false
    })

    it('should queue notification when user is not connected', () => {
      // Set up io but no connected users
      ;(service as any).io = {
        sockets: { adapter: { rooms: new Map() } },
        to: sinon.stub().returns({ emit: sinon.stub() }),
      }

      const result = service.sendToUser('user-1', 'test-event', { data: 'test' })
      expect(result).to.be.false
      // Notification should be queued
      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue).to.have.lengthOf(1)
      expect(queue[0].event).to.equal('test-event')
    })

    it('should send immediately when user is connected', () => {
      const emitStub = sinon.stub()
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))

      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: emitStub }),
      }

      const result = service.sendToUser('user-1', 'test-event', { data: 'test' })
      expect(result).to.be.true
      expect(emitStub.calledOnce).to.be.true
      expect(emitStub.calledWith('test-event', { data: 'test' })).to.be.true
    })

    it('names a chat in a new notice by the title the chat is shown with, one held since before too', () => {
      const emitStub = sinon.stub()
      ;(service as any).io = { sockets: { adapter: { rooms: new Map([['user-1', new Set(['socket-1'])]]) } }, to: sinon.stub().returns({ emit: emitStub }) }
      const title = 'Slack thread context: Bob: 40.'

      service.sendToUser('user-1', 'newNotification', { type: 'chatShared', message: `You can now open "${title}".`, payload: { chatTitle: title } })

      expect(emitStub.firstCall.args).to.deep.equal(['newNotification', { type: 'chatShared', message: 'You can now open "Untitled".', payload: { chatTitle: 'Untitled' } }])
    })

    describe('with Redis, a user with no socket here', () => {
      /** This replica's server, with no socket for user-1 here; asked, the other replicas answer `answers`. */
      function replicaWhereOthersAnswer(answers: unknown[]) {
        const emitStub = sinon.stub()
        const toStub = sinon.stub().returns({ emit: emitStub })
        const askStub = sinon.stub().resolves(answers)
        ;(service as any).io = { sockets: { adapter: { rooms: new Map() } }, to: toStub, serverSideEmitWithAck: askStub }
        ;(service as any).distributed = true
        return { emitStub, toStub, askStub }
      }
      const answered = () => new Promise((resolve) => setImmediate(resolve))

      it('gets it through Redis at once, and it is held here when no replica has a socket for them', async () => {
        const { emitStub, toStub, askStub } = replicaWhereOthersAnswer([false])

        const result = service.sendToUser('user-1', 'test-event', { data: 'test' })

        expect(result).to.be.true
        expect(toStub.calledOnceWith('user-1')).to.be.true
        expect(emitStub.calledOnceWith('test-event', { data: 'test' })).to.be.true
        await answered()
        expect(askStub.calledOnce).to.be.true
        expect(askStub.firstCall.args[1]).to.equal('user-1')
        expect((service as any).notificationQueue.get('user-1')).to.have.lengthOf(1)
      })

      it('has nothing held here when another replica has their socket, which got it through Redis', async () => {
        const { emitStub } = replicaWhereOthersAnswer([false, true])

        expect(service.sendToUser('user-1', 'test-event', { data: 'test' })).to.be.true
        await answered()

        expect(emitStub.calledOnceWith('test-event', { data: 'test' })).to.be.true
        expect((service as any).notificationQueue.has('user-1')).to.be.false
      })

      it('has what is sent while the answer is on its way held in order, after one question to the replicas', async () => {
        const { askStub } = replicaWhereOthersAnswer([])

        service.sendToUser('user-1', 'test-event', { n: 1 })
        service.sendToUser('user-1', 'test-event', { n: 2 })
        await answered()

        expect(askStub.calledOnce).to.be.true
        const held = (service as any).notificationQueue.get('user-1') as Array<{ data: unknown }>
        expect(held.map((h) => h.data)).to.deep.equal([{ n: 1 }, { n: 2 }])
      })
    })
  })

  describe('sendToOrg', () => {
    it('should return false when io is not initialized', () => {
      const result = service.sendToOrg('org-1', 'test-event', { data: 'test' })
      expect(result).to.be.false
    })

    it('should emit to org room when io is initialized', () => {
      const emitStub = sinon.stub()
      ;(service as any).io = {
        to: sinon.stub().returns({ emit: emitStub }),
      }

      const result = service.sendToOrg('org-1', 'test-event', { data: 'test' })
      expect(result).to.be.true
      expect(emitStub.calledOnce).to.be.true
      expect(emitStub.calledWith('test-event', { data: 'test' })).to.be.true
    })

    it('should emit to org:orgId room format', () => {
      const toStub = sinon.stub().returns({ emit: sinon.stub() })
      ;(service as any).io = { to: toStub }

      service.sendToOrg('org-123', 'event', {})
      expect(toStub.calledWith('org:org-123')).to.be.true
    })
  })

  describe('broadcastToAll', () => {
    it('should not throw when io is not initialized', () => {
      expect(() => service.broadcastToAll('test-event', { data: 'test' })).to.not.throw()
    })

    it('should emit to all clients when io is initialized', () => {
      const emitStub = sinon.stub()
      ;(service as any).io = { emit: emitStub }

      service.broadcastToAll('test-event', { data: 'test' })
      expect(emitStub.calledOnce).to.be.true
      expect(emitStub.calledWith('test-event', { data: 'test' })).to.be.true
    })
  })

  describe('shutdown', () => {
    it('should not throw when called without initialization', () => {
      expect(() => service.shutdown()).to.not.throw()
    })

    it('should clear internal state', () => {
      service.shutdown()
      // Should be safe to call multiple times
      expect(() => service.shutdown()).to.not.throw()
    })

    it("should disconnect this replica's sockets and close io", () => {
      const disconnectSockets = sinon.stub()
      const close = sinon.stub()
      ;(service as any).io = { local: { disconnectSockets }, close }

      service.shutdown()
      expect(disconnectSockets.calledWith(true)).to.be.true
      expect(close.calledOnce).to.be.true
      expect((service as any).io).to.be.null
    })

    it('should clear connected users', () => {
      ;(service as any).connectedUsers.add('user-1')
      service.shutdown()
      expect((service as any).connectedUsers.size).to.equal(0)
    })

    it('should clear queue processing interval', () => {
      const interval = setInterval(() => {}, 100000)
      ;(service as any).queueProcessingInterval = interval

      service.shutdown()
      expect((service as any).queueProcessingInterval).to.be.null
    })

    it('should clear all queued notifications and connected users', () => {
      ;(service as any).connectedUsers.add('user-1')
      ;(service as any).queueNotification('user-1', 'event', {})
      service.shutdown()
      expect((service as any).connectedUsers.size).to.equal(0)
      expect((service as any).notificationQueue.size).to.equal(0)
    })
  })


  describe('extractToken', () => {
    it('should extract token from Bearer format', () => {
      const result = (service as any).extractToken('Bearer mytoken123')
      expect(result).to.equal('mytoken123')
    })

    it('should return null for non-Bearer format', () => {
      const result = (service as any).extractToken('Basic abc123')
      expect(result).to.be.null
    })

    it('should return null for empty token', () => {
      const result = (service as any).extractToken('')
      expect(result).to.be.null
    })

    it('should return null for Bearer without token', () => {
      const result = (service as any).extractToken('Bearer')
      expect(result).to.be.null
    })

    it('should return null for just a single word (no space)', () => {
      const result = (service as any).extractToken('tokenonly')
      expect(result).to.be.null
    })

    it('should handle Bearer with multiple spaces', () => {
      const result = (service as any).extractToken('Bearer token with spaces')
      expect(result).to.equal('token')
    })
  })

  describe('queueNotification (private)', () => {
    it('should add notification to queue', () => {
      ;(service as any).queueNotification('user-1', 'event', { msg: 'hello' })
      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue).to.have.lengthOf(1)
      expect(queue[0].event).to.equal('event')
      expect(queue[0].data).to.deep.equal({ msg: 'hello' })
      expect(queue[0].retryCount).to.equal(0)
      expect(queue[0].userId).to.equal('user-1')
    })

    it('should create new queue for new user', () => {
      ;(service as any).queueNotification('new-user', 'event', {})
      expect((service as any).notificationQueue.has('new-user')).to.be.true
    })

    it('should add timestamp to queued notification', () => {
      const before = Date.now()
      ;(service as any).queueNotification('user-1', 'event', {})
      const after = Date.now()

      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue[0].timestamp).to.be.greaterThanOrEqual(before)
      expect(queue[0].timestamp).to.be.lessThanOrEqual(after)
    })

    it('should drop oldest when queue is full', () => {
      const maxSize = (service as any).MAX_QUEUE_SIZE_PER_USER
      for (let i = 0; i < maxSize + 5; i++) {
        ;(service as any).queueNotification('user-1', `event-${i}`, {})
      }
      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue.length).to.be.at.most(maxSize)
      // The oldest should have been dropped, so the first event should be event-5
      expect(queue[0].event).to.equal('event-5')
    })

    for (const [event, level] of [['newNotification', 'info'], ['inboxCount', 'warn']] as const) {
      it(`logs a full queue at ${level} when the dropped item is ${event}`, () => {
        const lines = { info: sinon.stub(Logger.prototype, 'info'), warn: sinon.stub(Logger.prototype, 'warn') }
        const maxSize = (service as any).MAX_QUEUE_SIZE_PER_USER
        ;(service as any).queueNotification('user-1', event, {})
        for (let i = 0; i < maxSize; i++) {
          ;(service as any).queueNotification('user-1', 'other', {})
        }
        const full = (['info', 'warn'] as const).filter((l) => lines[l].calledWith('Notification queue full, dropping oldest notification'))
        expect(full).to.deep.equal([level])
      })
    }

    for (const [name, events, level] of [
      ['only stored notices are dropped', ['newNotification', 'newNotification'], 'info'],
      ['another event is among the dropped', ['newNotification', 'inboxCount'], 'warn'],
    ] as const) {
      it(`logs items held again past the limit at ${level} when ${name}`, () => {
        const lines = { info: sinon.stub(Logger.prototype, 'info'), warn: sinon.stub(Logger.prototype, 'warn') }
        const maxSize = (service as any).MAX_QUEUE_SIZE_PER_USER
        const kept = Array.from({ length: maxSize }, () => 'other')
        ;(service as any).holdAgain('user-1', [...events, ...kept].map((event, seq) => ({ userId: 'user-1', event, data: {}, seq })))
        const full = (['info', 'warn'] as const).filter((l) => lines[l].calledWith('Notification queue full, dropping oldest notifications'))
        expect(full).to.deep.equal([level])
        expect((service as any).notificationQueue.get('user-1')).to.have.lengthOf(maxSize)
      })
    }

    it('should accumulate notifications for the same user', () => {
      ;(service as any).queueNotification('user-1', 'event-1', {})
      ;(service as any).queueNotification('user-1', 'event-2', {})
      ;(service as any).queueNotification('user-1', 'event-3', {})

      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue).to.have.lengthOf(3)
    })

    it('should maintain separate queues for different users', () => {
      ;(service as any).queueNotification('user-1', 'event-a', {})
      ;(service as any).queueNotification('user-2', 'event-b', {})

      expect((service as any).notificationQueue.get('user-1')).to.have.lengthOf(1)
      expect((service as any).notificationQueue.get('user-2')).to.have.lengthOf(1)
    })
  })

  describe('isUserConnected (private)', () => {
    it('should return false when io is not initialized', () => {
      const result = (service as any).isUserConnected('user-1')
      expect(result).to.be.false
    })

    it('should return false when user has no room', () => {
      ;(service as any).io = {
        sockets: { adapter: { rooms: new Map() } },
      }

      const result = (service as any).isUserConnected('user-1')
      expect(result).to.be.false
    })

    it('should return false when user room is empty', () => {
      const rooms = new Map()
      rooms.set('user-1', new Set())
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
      }

      const result = (service as any).isUserConnected('user-1')
      expect(result).to.be.false
    })

    it('should return true when user room has sockets', () => {
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
      }

      const result = (service as any).isUserConnected('user-1')
      expect(result).to.be.true
    })
  })

  describe('sendToUserDirect (private)', () => {
    it('should return false when io is not initialized', () => {
      const result = (service as any).sendToUserDirect('user-1', 'event', {})
      expect(result).to.be.false
    })

    it('should emit event and return true when io is initialized', () => {
      const emitStub = sinon.stub()
      ;(service as any).io = {
        to: sinon.stub().returns({ emit: emitStub }),
      }

      const result = (service as any).sendToUserDirect('user-1', 'event', { data: 'test' })
      expect(result).to.be.true
      expect(emitStub.calledOnce).to.be.true
    })
  })

  describe('queued pushes checked again on connect', () => {
    function connected() {
      const emitStub = sinon.stub()
      const rooms = new Map([['user-1', new Set(['socket-1'])]])
      ;(service as any).io = { sockets: { adapter: { rooms } }, to: sinon.stub().returns({ emit: emitStub }) }
      return emitStub
    }
    const settled = () => new Promise((resolve) => setImmediate(resolve))

    it('sends only what the check keeps, asking once for the whole queue', async () => {
      const check = sinon.stub().resolves([false, true])
      service.useQueuedPushCheck(check)
      ;(service as any).queueNotification('user-1', 'newNotification', { n: 'left chat' })
      ;(service as any).queueNotification('user-1', 'newNotification', { n: 'still in' })
      const emitStub = connected()

      ;(service as any).processQueuedNotificationsForUser('user-1')
      await settled()

      expect(check.calledOnce).to.be.true
      expect(check.firstCall.args[0]).to.equal('user-1')
      expect(check.firstCall.args[1].map((q: { data: unknown }) => q.data)).to.deep.equal([{ n: 'left chat' }, { n: 'still in' }])
      expect(emitStub.callCount).to.equal(1)
      expect(emitStub.firstCall.args).to.deep.equal(['newNotification', { n: 'still in' }])
      expect((service as any).notificationQueue.has('user-1')).to.be.false
    })

    it('sends none of them when the check fails', async () => {
      service.useQueuedPushCheck(sinon.stub().rejects(new Error('down')))
      ;(service as any).queueNotification('user-1', 'newNotification', { n: 1 })
      const emitStub = connected()

      ;(service as any).processQueuedNotificationsForUser('user-1')
      await settled()

      expect(emitStub.called).to.be.false
      expect((service as any).notificationQueue.has('user-1')).to.be.false
    })

    it('holds what it keeps again when the user went away while it was checked', async () => {
      service.useQueuedPushCheck(sinon.stub().resolves([true]))
      ;(service as any).queueNotification('user-1', 'newNotification', { n: 1 })
      const emitStub = connected()

      ;(service as any).processQueuedNotificationsForUser('user-1')
      ;(service as any).io.sockets.adapter.rooms.delete('user-1')
      await settled()

      expect(emitStub.called).to.be.false
      expect((service as any).notificationQueue.get('user-1').map((q: { data: unknown }) => q.data)).to.deep.equal([{ n: 1 }])
    })

    it('a check that throws before it returns a promise drops the batch as a failed check, and throws nothing', async () => {
      service.useQueuedPushCheck(sinon.stub().throws(new Error('sync')))
      const warned = sinon.stub(Logger.prototype, 'warn')
      ;(service as any).queueNotification('user-1', 'newNotification', { n: 1 })
      const emitStub = connected()

      expect(() => (service as any).processQueuedNotificationsForUser('user-1')).not.to.throw()
      await settled()

      expect(emitStub.called).to.be.false
      const dropped = warned.args.find(([message]) => message === 'Held notifications dropped: the check failed')
      expect(dropped?.[1]).to.deep.equal({ target_user_id: 'user-1', count: 1, error_type: 'Error' })
      expect((service as any).notificationQueue.has('user-1')).to.be.false
    })

    it('held again, the checked batch and what came since keep to the per-user limit, the oldest dropped', async () => {
      service.useQueuedPushCheck(async (_u, queued) => queued.map(() => true))
      const max = (service as any).MAX_QUEUE_SIZE_PER_USER as number
      for (let n = 0; n < max; n++) (service as any).queueNotification('user-1', 'newNotification', { n })
      connected()

      ;(service as any).processQueuedNotificationsForUser('user-1')
      ;(service as any).io.sockets.adapter.rooms.delete('user-1')
      for (let n = max; n < 2 * max; n++) (service as any).queueNotification('user-1', 'newNotification', { n })
      await settled()

      const held = (service as any).notificationQueue.get('user-1') as Array<{ data: { n: number } }>
      expect(held).to.have.lengthOf(max)
      expect(held[0]?.data.n).to.equal(max)
      expect(held[max - 1]?.data.n).to.equal(2 * max - 1)
    })

    it('two checks that overlap keep the newest at the per-user limit, whichever finishes first', async () => {
      const answers: Array<(keep: boolean[]) => void> = []
      service.useQueuedPushCheck((_u, queued) => new Promise((resolve) => answers.push(() => resolve(queued.map(() => true)))))
      const max = (service as any).MAX_QUEUE_SIZE_PER_USER as number
      const queueAt = (from: number, at: number) => {
        for (let n = from; n < from + max; n++) (service as any).queueNotification('user-1', 'newNotification', { n })
        for (const q of (service as any).notificationQueue.get('user-1')) q.timestamp = at
      }
      connected()
      queueAt(0, 1000) // A, older
      ;(service as any).processQueuedNotificationsForUser('user-1')
      queueAt(max, 2000) // B, newer
      ;(service as any).processQueuedNotificationsForUser('user-1')
      ;(service as any).io.sockets.adapter.rooms.delete('user-1')
      await settled()

      answers[0]!([]) // A's check finishes first
      await settled()
      answers[1]!([])
      await settled()

      const held = (service as any).notificationQueue.get('user-1') as Array<{ data: { n: number } }>
      expect(held).to.have.lengthOf(max)
      expect(held[0]?.data.n).to.equal(max)
      expect(held[max - 1]?.data.n).to.equal(2 * max - 1)
    })

    for (const first of ['older', 'newer'] as const) {
      it(`two checks of batches queued in the same millisecond keep the newer at the per-user limit when the ${first} check finishes first`, async () => {
        const answers: Array<() => void> = []
        service.useQueuedPushCheck((_u, queued) => new Promise((resolve) => answers.push(() => resolve(queued.map(() => true)))))
        const max = (service as any).MAX_QUEUE_SIZE_PER_USER as number
        const queueAt = (from: number) => {
          for (let n = from; n < from + max; n++) (service as any).queueNotification('user-1', 'newNotification', { n })
          for (const q of (service as any).notificationQueue.get('user-1')) q.timestamp = 1000
        }
        connected()
        queueAt(0) // A, older
        ;(service as any).processQueuedNotificationsForUser('user-1')
        queueAt(max) // B, newer, same timestamp
        ;(service as any).processQueuedNotificationsForUser('user-1')
        ;(service as any).io.sockets.adapter.rooms.delete('user-1')
        await settled()

        const order = first === 'older' ? [0, 1] : [1, 0]
        for (const i of order) {
          answers[i]!()
          await settled()
        }

        const held = (service as any).notificationQueue.get('user-1') as Array<{ data: { n: number } }>
        expect(held).to.have.lengthOf(max)
        expect(held[0]?.data.n).to.equal(max)
        expect(held[max - 1]?.data.n).to.equal(2 * max - 1)
      })
    }

    describe('for a user another replica said it has', () => {
      /** No socket here; asked again after the check, the other replicas answer `answers`. */
      function elsewhere(answers: unknown[]) {
        const emitStub = sinon.stub()
        const askStub = sinon.stub().resolves(answers)
        ;(service as any).io = {
          sockets: { adapter: { rooms: new Map() } },
          to: sinon.stub().returns({ emit: emitStub }),
          serverSideEmitWithAck: askStub,
        }
        return { emitStub, askStub }
      }

      it('sends what the check keeps when the user is still connected there', async () => {
        service.useQueuedPushCheck(sinon.stub().resolves([true]))
        ;(service as any).queueNotification('user-1', 'newNotification', { n: 1 })
        const { emitStub, askStub } = elsewhere([false, true])

        ;(service as any).processQueuedNotificationsForUser('user-1', true)
        await settled()
        await settled()

        expect(askStub.calledOnce).to.be.true
        expect(emitStub.calledOnceWith('newNotification', { n: 1 })).to.be.true
        expect((service as any).notificationQueue.has('user-1')).to.be.false
      })

      it('holds what the check keeps again when the user left that replica while it was checked', async () => {
        service.useQueuedPushCheck(sinon.stub().resolves([true]))
        ;(service as any).queueNotification('user-1', 'newNotification', { n: 1 })
        const { emitStub } = elsewhere([false])

        ;(service as any).processQueuedNotificationsForUser('user-1', true)
        await settled()
        await settled()

        expect(emitStub.called).to.be.false
        expect((service as any).notificationQueue.get('user-1').map((q: { data: unknown }) => q.data)).to.deep.equal([{ n: 1 }])
      })
    })
  })

  describe('processQueuedNotificationsForUser (private)', () => {
    it('should do nothing when queue is empty', () => {
      expect(() => {
        ;(service as any).processQueuedNotificationsForUser('user-1')
      }).to.not.throw()
    })

    it('should do nothing when user not connected', () => {
      ;(service as any).queueNotification('user-1', 'event', {})
      ;(service as any).processQueuedNotificationsForUser('user-1')
      // Queue should remain since user is not connected
      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue).to.have.lengthOf(1)
    })

    it('should deliver queued notifications when user is connected', () => {
      const emitStub = sinon.stub()
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: emitStub }),
      }

      ;(service as any).queueNotification('user-1', 'event-1', { msg: 'hello' })
      ;(service as any).queueNotification('user-1', 'event-2', { msg: 'world' })
      ;(service as any).processQueuedNotificationsForUser('user-1')

      // Both notifications should have been delivered
      expect(emitStub.callCount).to.equal(2)
      // Queue should be cleared
      expect((service as any).notificationQueue.has('user-1')).to.be.false
    })

    it('should do nothing when queue does not exist for user', () => {
      expect(() => {
        ;(service as any).processQueuedNotificationsForUser('non-existent-user')
      }).to.not.throw()
    })

    it('should handle failed send by incrementing retry count', () => {
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))

      // First call to sendToUserDirect returns false (simulating failure)
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: sinon.stub() }),
      }

      // Override sendToUserDirect to fail
      sinon.stub(service as any, 'sendToUserDirect').returns(false)

      ;(service as any).queueNotification('user-1', 'event', {})
      ;(service as any).processQueuedNotificationsForUser('user-1')

      // Notification should remain in queue with incremented retry count
      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue).to.have.lengthOf(1)
      expect(queue[0].retryCount).to.equal(1)
    })

    it('should drop notification after max retry count', () => {
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: sinon.stub() }),
      }

      sinon.stub(service as any, 'sendToUserDirect').returns(false)

      // Add notification with retryCount already at max - 1
      const maxRetry = (service as any).MAX_RETRY_COUNT
      ;(service as any).notificationQueue.set('user-1', [{
        userId: 'user-1',
        event: 'event',
        data: {},
        timestamp: Date.now(),
        retryCount: maxRetry - 1,
      }])

      ;(service as any).processQueuedNotificationsForUser('user-1')

      // Notification should be dropped (queue cleared)
      expect((service as any).notificationQueue.has('user-1')).to.be.false
    })
  })

  describe('startQueueProcessing (private)', () => {
    it('should not start duplicate interval', () => {
      ;(service as any).queueProcessingInterval = setInterval(() => {}, 100000)
      const orig = (service as any).queueProcessingInterval
      ;(service as any).startQueueProcessing()
      // Should still be the same interval
      expect((service as any).queueProcessingInterval).to.equal(orig)
      clearInterval(orig)
      ;(service as any).queueProcessingInterval = null
    })

    it('should set up interval when not already running', () => {
      ;(service as any).queueProcessingInterval = null
      ;(service as any).startQueueProcessing()
      expect((service as any).queueProcessingInterval).to.not.be.null
      clearInterval((service as any).queueProcessingInterval)
      ;(service as any).queueProcessingInterval = null
    })
  })

  describe('shutdown with queued notifications', () => {
    it('should clear all queued notifications and connected users', () => {
      ;(service as any).connectedUsers.add('user-1')
      ;(service as any).queueNotification('user-1', 'event', {})
      service.shutdown()
      expect((service as any).connectedUsers.size).to.equal(0)
      expect((service as any).notificationQueue.size).to.equal(0)
    })
  })

  describe('constants', () => {
    it('should have MAX_RETRY_COUNT of 3', () => {
      expect((service as any).MAX_RETRY_COUNT).to.equal(3)
    })

    it('should have QUEUE_PROCESSING_INTERVAL_MS of 5000', () => {
      expect((service as any).QUEUE_PROCESSING_INTERVAL_MS).to.equal(5000)
    })

    it('should have MAX_QUEUE_SIZE_PER_USER of 100', () => {
      expect((service as any).MAX_QUEUE_SIZE_PER_USER).to.equal(100)
    })
  })

  describe('deliverQueued (private): what stays keeps to the per-user limit', () => {
    it('merges the unsent with what came since and drops the oldest past the limit', () => {
      const max = (service as any).MAX_QUEUE_SIZE_PER_USER as number
      ;(service as any).io = undefined // nothing can be sent: every item stays for a retry
      const batch = Array.from({ length: max }, (_, n) => ({ userId: 'user-1', event: 'e', data: { n }, timestamp: 0, seq: n - max, retryCount: 0 }))
      for (let n = max; n < max + 10; n++) (service as any).queueNotification('user-1', 'e', { n })

      ;(service as any).deliverQueued('user-1', batch)

      const held = (service as any).notificationQueue.get('user-1') as Array<{ data: { n: number } }>
      expect(held).to.have.lengthOf(max)
      expect(held[0]?.data.n).to.equal(10)
      expect(held[max - 1]?.data.n).to.equal(max + 9)
    })
  })

  describe('processQueuedNotificationsForUser - error in send', () => {
    it('should handle exception during send and increment retry', () => {
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: sinon.stub() }),
      }

      sinon.stub(service as any, 'sendToUserDirect').throws(new Error('Emit failed'))

      ;(service as any).queueNotification('user-1', 'event', {})
      ;(service as any).processQueuedNotificationsForUser('user-1')

      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue).to.have.lengthOf(1)
      expect(queue[0].retryCount).to.equal(1)
    })

    it('should drop notification on exception when retry count at max', () => {
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: sinon.stub() }),
      }

      sinon.stub(service as any, 'sendToUserDirect').throws(new Error('Emit failed'))

      const maxRetry = (service as any).MAX_RETRY_COUNT
      ;(service as any).notificationQueue.set('user-1', [{
        userId: 'user-1',
        event: 'event',
        data: {},
        timestamp: Date.now(),
        retryCount: maxRetry - 1,
      }])

      ;(service as any).processQueuedNotificationsForUser('user-1')

      expect((service as any).notificationQueue.has('user-1')).to.be.false
    })

    it('should handle non-Error exception during send', () => {
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: sinon.stub() }),
      }

      sinon.stub(service as any, 'sendToUserDirect').throws('string error')

      ;(service as any).queueNotification('user-1', 'event', {})
      ;(service as any).processQueuedNotificationsForUser('user-1')

      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue).to.have.lengthOf(1)
      expect(queue[0].retryCount).to.equal(1)
    })

    it('should keep remaining notifications when some succeed and some fail', () => {
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: sinon.stub() }),
      }

      const sendStub = sinon.stub(service as any, 'sendToUserDirect')
      sendStub.onFirstCall().returns(true) // success
      sendStub.onSecondCall().returns(false) // fail

      ;(service as any).queueNotification('user-1', 'event-1', {})
      ;(service as any).queueNotification('user-1', 'event-2', {})
      ;(service as any).processQueuedNotificationsForUser('user-1')

      const queue = (service as any).notificationQueue.get('user-1')
      expect(queue).to.have.lengthOf(1)
      expect(queue[0].event).to.equal('event-2')
    })
  })

  describe('shutdown - with pending notifications count logging', () => {
    it('should log queued notification count during shutdown', () => {
      const disconnectSockets = sinon.stub()
      const close = sinon.stub()
      // This replica's sockets: through the Redis adapter a plain disconnect would drop every replica's.
      ;(service as any).io = { local: { disconnectSockets }, close }
      ;(service as any).queueNotification('user-1', 'event-1', {})
      ;(service as any).queueNotification('user-1', 'event-2', {})
      ;(service as any).queueNotification('user-2', 'event-3', {})

      service.shutdown()

      expect(disconnectSockets.calledWith(true)).to.be.true
      expect(close.calledOnce).to.be.true
      expect((service as any).notificationQueue.size).to.equal(0)
    })
  })

  describe('extractToken edge cases', () => {
    it('should return null for undefined/falsy input', () => {
      // extractToken defaults falsy to 'hfgh' which is not 'Bearer ...'
      const result = (service as any).extractToken(undefined)
      expect(result).to.be.null
    })

    it('should return null for null input', () => {
      const result = (service as any).extractToken(null)
      expect(result).to.be.null
    })
  })

  describe('emitForceLogout', () => {
    it('should return false when io is not initialized', () => {
      const result = service.emitForceLogout('user-1')
      expect(result).to.be.false
    })

    it('should return false when userId is empty', () => {
      ;(service as any).io = {
        sockets: { adapter: { rooms: new Map() } },
        to: sinon.stub().returns({ emit: sinon.stub() }),
      }
      const result = service.emitForceLogout('')
      expect(result).to.be.false
    })

    it('emits with no socket on this replica, since another replica may hold one', () => {
      const emitStub = sinon.stub()
      ;(service as any).io = {
        sockets: { adapter: { rooms: new Map() } },
        to: sinon.stub().returns({ emit: emitStub }),
      }
      const result = service.emitForceLogout('user-1')
      expect(result).to.be.true
      expect(emitStub.calledOnceWith('force_logout', { reason: 'role_changed' })).to.be.true
    })

    it('should emit force_logout and return true when user is connected', () => {
      const emitStub = sinon.stub()
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: emitStub }),
      }

      const result = service.emitForceLogout('user-1', 'role_changed')
      expect(result).to.be.true
      expect(emitStub.calledWith('force_logout', { reason: 'role_changed' })).to.be.true
    })

    it('should use default reason of role_changed', () => {
      const emitStub = sinon.stub()
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: emitStub }),
      }

      service.emitForceLogout('user-1')
      expect(emitStub.calledWith('force_logout', { reason: 'role_changed' })).to.be.true
    })

    it('should accept missing_role reason', () => {
      const emitStub = sinon.stub()
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: emitStub }),
      }

      service.emitForceLogout('user-1', 'missing_role')
      expect(emitStub.calledWith('force_logout', { reason: 'missing_role' })).to.be.true
    })

    it('should accept invalid_token reason', () => {
      const emitStub = sinon.stub()
      const rooms = new Map()
      rooms.set('user-1', new Set(['socket-1']))
      ;(service as any).io = {
        sockets: { adapter: { rooms } },
        to: sinon.stub().returns({ emit: emitStub }),
      }

      service.emitForceLogout('user-1', 'invalid_token')
      expect(emitStub.calledWith('force_logout', { reason: 'invalid_token' })).to.be.true
    })
  })
})
