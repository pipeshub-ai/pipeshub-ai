import { readFileSync } from 'fs'
import { createServer, type Http2Server, type ServerHttp2Session } from 'http2'
import { createServer as createHttpServer } from 'http'
import { createServer as createTcpServer, type AddressInfo, type Server, type Socket } from 'net'
import { createServer as createTlsServer } from 'tls'
import { execFileSync } from 'child_process'
import { mkdtempSync, rmSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import { inspect } from 'util'
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as etcd3 from 'etcd3'
import { Logger } from '../../../../src/libs/services/logger.service'
import {
  KVStoreMigrationService,
  MigrationConfig,
  MigrationResult,
  checkAndMigrateIfNeeded,
  MIGRATION_FLAG_KEY,
  GENERATED_KEYS,
  EtcdLost,
} from '../../../../src/libs/keyValueStore/migration/kvStoreMigration.service'

/**
 * etcd as the client shows it: a listing of names, and one key with its value and lease. A listing with the values is
 * refused, as one above 4 MiB is. A key in `leased` carries a lease.
 */
const fakeEtcd = (
  keys: Record<string, string>,
  leased: readonly string[] = [],
  beforeRead?: () => Promise<void>,
) => ({
  getAll: () => ({
    options() {
      return this
    },
    keys: async () => Object.keys(keys),
    exec: async () => {
      throw new Error('8 RESOURCE_EXHAUSTED: Received message larger than max')
    },
  }),
  get: (k: string) => {
    const read = async () => (await beforeRead?.(), keys[k])
    return {
      string: async () => (await read()) ?? null,
      exec: async () => {
        const value = await read()
        const kv = value === undefined ? [] : [{ value: Buffer.from(value), lease: leased.includes(k) ? '7587' : '0' }]
        return { kvs: kv }
      },
    }
  },
  close: async () => {},
})

/** The script that writes the copy's mark, on a Redis that is a map. */
const marking = (data: Map<string, string>) => async (script: string, _keys: number, key: string) => {
  if (script.includes("== 'true'")) {
    if (data.get(key) === 'true') return 0
    data.set(key, 'copying')
  }
  return 1
}

describe('libs/keyValueStore/migration/kvStoreMigration.service', () => {
  afterEach(() => {
    sinon.restore()
  })

  const mockConfig: MigrationConfig = {
    etcd: {
      host: 'localhost',
      port: 2379,
      dialTimeout: 5000,
    },
    redis: {
      host: 'localhost',
      port: 6379,
      password: 'test-password',
      db: 0,
      keyPrefix: 'pipeshub:kv:',
    },
  }

  describe('MigrationConfig interface', () => {
    it('should allow creating conforming objects with required fields', () => {
      const config: MigrationConfig = {
        etcd: { host: 'etcd-host', port: 2379 },
        redis: { host: 'redis-host', port: 6379 },
      }
      expect(config.etcd.host).to.equal('etcd-host')
      expect(config.redis.host).to.equal('redis-host')
    })

    it('should allow optional fields', () => {
      const config: MigrationConfig = {
        etcd: { host: 'etcd-host', port: 2379, dialTimeout: 10000 },
        redis: {
          host: 'redis-host',
          port: 6379,
          username: 'admin',
          password: 'secret',
          db: 1,
          tls: true,
          keyPrefix: 'custom:prefix:',
        },
      }
      expect(config.etcd.dialTimeout).to.equal(10000)
      expect(config.redis.tls).to.be.true
      expect(config.redis.keyPrefix).to.equal('custom:prefix:')
    })
  })

  describe('MigrationResult interface', () => {
    it('should allow creating conforming objects', () => {
      const result: MigrationResult = {
        success: true,
        migratedKeys: ['key1', 'key2'],
        failedKeys: [],
        skippedKeys: ['key3'],
      }
      expect(result.success).to.be.true
      expect(result.migratedKeys).to.have.lengthOf(2)
      expect(result.failedKeys).to.have.lengthOf(0)
      expect(result.skippedKeys).to.have.lengthOf(1)
    })

    it('should allow optional error field', () => {
      const result: MigrationResult = {
        success: false,
        migratedKeys: [],
        failedKeys: ['key1'],
        skippedKeys: [],
        error: 'Connection failed',
      }
      expect(result.error).to.equal('Connection failed')
    })
  })

  describe('KVStoreMigrationService', () => {
    it('should be a class that can be instantiated', () => {
      expect(KVStoreMigrationService).to.be.a('function')
      const service = new KVStoreMigrationService(mockConfig)
      expect(service).to.be.instanceOf(KVStoreMigrationService)
    })

    it('should have isMigrationCompleted method', () => {
      const service = new KVStoreMigrationService(mockConfig)
      expect(service.isMigrationCompleted).to.be.a('function')
    })

    it('should have isEtcdAvailable method', () => {
      const service = new KVStoreMigrationService(mockConfig)
      expect(service.isEtcdAvailable).to.be.a('function')
    })

    it('should have hasRedisData method', () => {
      const service = new KVStoreMigrationService(mockConfig)
      expect(service.hasRedisData).to.be.a('function')
    })

    it('should have migrate method', () => {
      const service = new KVStoreMigrationService(mockConfig)
      expect(service.migrate).to.be.a('function')
    })

    it('should store the config during construction', () => {
      const service = new KVStoreMigrationService(mockConfig)
      expect((service as any).config).to.deep.equal(mockConfig)
    })

    it('should initialize with null etcd and redis clients', () => {
      const service = new KVStoreMigrationService(mockConfig)
      expect((service as any).etcdClient).to.be.null
      expect((service as any).redisClient).to.be.null
    })

    describe('isMigrationCompleted', () => {
      const unreadable = () => {
        const quit = sinon.stub().rejects(new Error('Connection is closed.'))
        sinon.stub(KVStoreMigrationService.prototype as any, 'redisProvider').returns({
          createClient: () => ({ get: sinon.stub().rejects(new Error('read ECONNRESET')), quit }),
        })
      }

      it('throws when the flag cannot be read: unreadable is not "not completed"', async () => {
        unreadable()
        const error = await new KVStoreMigrationService(mockConfig).isMigrationCompleted().then(() => undefined, (e: Error) => e)
        expect(error?.message).to.contain('nothing was copied').and.contain('ECONNRESET')
      })

      it('copies nothing when the flag cannot be read', async () => {
        unreadable()
        const etcd = sinon.stub(KVStoreMigrationService.prototype, 'isEtcdAvailable').resolves(true)
        const migrate = sinon.stub(KVStoreMigrationService.prototype, 'migrate')
        const error = await checkAndMigrateIfNeeded(mockConfig).then(() => undefined, (e: Error) => e)
        expect(error).to.be.instanceOf(Error)
        expect(etcd.called || migrate.called).to.be.false
      })
    })

    describe('isEtcdAvailable, towards something that is there or may be', () => {
      let dir: string
      let tls: { caFile: string; certFile: string; keyFile: string }
      const open: Server[] = []
      const sockets = new Set<Socket>()

      before(() => {
        dir = mkdtempSync(join(tmpdir(), 'etcd-tls-'))
        tls = { caFile: join(dir, 'crt'), certFile: join(dir, 'crt'), keyFile: join(dir, 'key') }
        execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=localhost', '-keyout', tls.keyFile, '-out', tls.certFile], { stdio: 'ignore' })
      })
      after(() => rmSync(dir, { recursive: true, force: true }))
      afterEach(() => {
        for (const socket of sockets) socket.destroy()
        sockets.clear()
        for (const server of open.splice(0)) server.close()
      })

      const listening = async (server: Server): Promise<number> => {
        open.push(server)
        server.on('connection', (socket) => {
          sockets.add(socket)
          socket.on('error', () => undefined)
        })
        await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
        return (server.address() as AddressInfo).port
      }
      const asked = (etcd: Partial<MigrationConfig['etcd']> & { port: number }) =>
        new KVStoreMigrationService({ ...mockConfig, etcd: { host: '127.0.0.1', dialTimeout: 500, callTimeout: 200, ...etcd } })
          .isEtcdAvailable()
      const cannotBeAsked = async (answer: Promise<boolean>): Promise<void> => {
        const error = await answer.then(() => undefined, (e: unknown) => e)
        expect(error).to.be.instanceOf(EtcdLost)
        expect((error as Error).message).to.match(/^etcd cannot be asked: ./)
        expect((error as { cause?: unknown }).cause).to.be.instanceOf(Error)
      }

      for (const [name, server, client] of [
        ['takes the connection and says nothing', () => createTcpServer(), {}],
        ['takes the connection and closes it', () => createTcpServer((socket) => socket.end()), {}],
        ['is something else that answers', () => createHttpServer((_request, response) => response.end('no')), {}],
        ['speaks TLS to a client without it', () => createTlsServer({ cert: readFileSync(tls.certFile), key: readFileSync(tls.keyFile) }), {}],
        ['speaks no TLS to a client with it', () => createTcpServer((socket) => socket.end('no')), { tls: true }],
        ['is there while the certificate files are not', () => createTcpServer(), { tls: { caFile: '/absent/ca', certFile: '/absent/crt', keyFile: '/absent/key' } }],
      ] as const)
        it(`cannot say there is no etcd where what listens ${name}`, async () => {
          const port = await listening(server() as Server)
          const given = 'tls' in client ? (client.tls === true ? tls : client.tls) : undefined
          await cannotBeAsked(asked({ port, ...(given && { tls: given }) }))
        }).timeout(10_000)

      /** etcd fails the call; what the name and its addresses then say is all there is to go by. */
      const failing = (error: Error = new etcd3.GRPCDeadlineExceededError('4 DEADLINE_EXCEEDED')) =>
        sinon.stub(etcd3, 'Etcd3').callsFake(() => ({ maintenance: { status: sinon.stub().rejects(error) }, close: sinon.stub() }) as any)
      const resolves = (...addresses: string[]) =>
        sinon.stub(require('dns/promises'), 'lookup').resolves(addresses.map((address) => ({ address, family: 4 })) as never)
      /** No dial leaves the machine: each address answers as named. */
      const answers = (byAddress: Record<string, string>) =>
        sinon.stub(require('net'), 'connect').callsFake((({ host }: { host: string }) => {
          const socket = new (require('events').EventEmitter)()
          socket.destroy = () => undefined
          socket.setTimeout = (_ms: number, expired: () => void) => {
            if (byAddress[host] === 'dropped') setImmediate(expired)
          }
          const code = byAddress[host]!
          if (code !== 'dropped')
            setImmediate(() => (code === 'open' ? socket.emit('connect') : socket.emit('error', Object.assign(new Error(code), { code }))))
          return socket
        }) as never)

      for (const code of ['ENOTFOUND', 'EAI_AGAIN']) {
        it(`is false where the name does not resolve: ${code}`, async () => {
          failing()
          sinon.stub(require('dns/promises'), 'lookup').rejects(Object.assign(new Error(code), { code }))
          expect(await asked({ host: 'etcd', port: 2379 })).to.equal(false)
        })
      }

      // what is left of the address where ETCD_URL is removed, and where the chart runs no etcd
      it('is false for the default address with nothing on it', async () => {
        expect(await asked({ host: 'http://localhost', port: 1 })).to.equal(false)
      })

      it('names the address without the user and password a URL can carry', () => {
        const service = new KVStoreMigrationService({ ...mockConfig, etcd: { host: 'https://user:secret@etcd.internal', port: 2379 } })
        expect(service.etcdAddress()).to.equal('etcd.internal:2379')
      })

      it('cannot say there is none where the name cannot be looked up for another reason', async () => {
        failing()
        sinon.stub(require('dns/promises'), 'lookup').rejects(Object.assign(new Error('EPERM'), { code: 'EPERM' }))
        await cannotBeAsked(asked({ host: 'etcd', port: 2379 }))
      })

      for (const [name, addresses, there] of [
        ['every address refuses', { '192.0.2.1': 'ECONNREFUSED', '192.0.2.2': 'ECONNREFUSED' }, false],
        ['the packets are dropped', { '192.0.2.1': 'dropped' }, true],
        ['there is no route', { '192.0.2.1': 'EHOSTUNREACH' }, true],
        ['the network is unreachable', { '192.0.2.1': 'ENETUNREACH' }, true],
        ['one address of two refuses', { '192.0.2.1': 'ECONNREFUSED', '192.0.2.2': 'dropped' }, true],
        ['one address of two takes the connection', { '192.0.2.1': 'ECONNREFUSED', '192.0.2.2': 'open' }, true],
        // localhost on a host without IPv6 whose hosts file still names ::1
        ['this host has no IPv6 and the other address refuses', { '::1': 'EAFNOSUPPORT', '127.0.0.1': 'ECONNREFUSED' }, false],
        ['this host does not have one address and the other refuses', { '::1': 'EADDRNOTAVAIL', '127.0.0.1': 'ECONNREFUSED' }, false],
        ['this host has none of the addresses', { '::1': 'EADDRNOTAVAIL' }, true],
      ] as const)
        it(`${there ? 'cannot say there is no etcd' : 'is false'} where ${name}`, async () => {
          failing()
          resolves(...Object.keys(addresses))
          answers(addresses)
          const answer = asked({ host: 'etcd', port: 2379 })
          if (there) await cannotBeAsked(answer)
          else expect(await answer).to.equal(false)
        })
    })

    describe('isEtcdAvailable', () => {
      // the ways an operator stops etcd while ETCD_URL stays set: nothing answers, and its certificates may be gone
      for (const [name, etcd] of [
        ['nothing listens', { host: '127.0.0.1', port: 1 }],
        ['the name does not resolve', { host: 'etcd.invalid', port: 2379 }],
        ['the certificate files are absent', { host: '127.0.0.1', port: 1, tls: { caFile: '/absent/ca', certFile: '/absent/crt', keyFile: '/absent/key' } }],
      ] as const)
        it(`is false when ${name}`, async () => {
          const service = new KVStoreMigrationService({ ...mockConfig, etcd: { ...etcd, dialTimeout: 500 } })
          expect(await service.isEtcdAvailable()).to.equal(false)
        })

      describe('an address that is not only a host name', () => {
        const at = (host: string, port: number) => new KVStoreMigrationService({ ...mockConfig, etcd: { host, port, callTimeout: 200 } })
        const lost = (service: KVStoreMigrationService) =>
          service.isEtcdAvailable().then((found) => `answered ${String(found)}`, (e: Error) => `${e.constructor.name}: ${e.message}`)

        it('never gives the client, a message or a log line the user and password in it', async () => {
          const records = sinon.stub(Logger.prototype, 'warn')
          const client = sinon.spy(etcd3, 'Etcd3')
          const service = at('http://root:hunter2@127.0.0.1', 1)
          expect(await service.isEtcdAvailable()).to.equal(false)
          expect(service.etcdAddress()).to.equal('127.0.0.1:1')
          expect((client.firstCall.args[0] as etcd3.IOptions).hosts).to.deep.equal(['http://127.0.0.1:1'])
          const said = records.getCalls().flatMap((call) => call.args.map((a) => inspect(a, { depth: 6 }))).join()
          expect(said).to.contain('etcd is not available').and.not.contain('hunter2')
        })

        it('takes an IPv6 address without brackets', async () => {
          const service = at('::1', 1)
          expect(service.etcdAddress()).to.equal('[::1]:1')
          // false, or lost where this machine has no IPv6; never an address that cannot be read
          expect(await lost(service)).not.to.contain('Invalid URL').and.not.contain('is not')
        })

        for (const [name, host, port, words] of [
          ['a port that is no number', 'etcd', Number.NaN, 'ETCD_PORT is not a port number'],
          ['a port that is no whole number', 'etcd', 2379.5, 'ETCD_PORT is not a port number'],
          ['a port out of range', 'etcd', 70_000, 'ETCD_PORT is not a port number'],
          ['a host that is none', 'http://root:hunter2@et cd', 2379, 'ETCD_HOST is not a host name'],
          // a raw / ? or # ends the host early, so the start of the password would be the host, and be printed as one
          ['a password with a raw /', 'http://hunter2/x@etcd', 2379, 'ETCD_HOST is not a host name'],
          ['a password with a raw ?', 'hunter2?x@etcd', 2379, 'ETCD_HOST is not a host name'],
          ['a password with a raw #', 'hunter2#x@etcd', 2379, 'ETCD_HOST is not a host name'],
        ] as const)
          it(`names the setting for ${name}`, async () => {
            const service = at(host, port)
            expect(await lost(service)).to.equal(`EtcdLost: ${words}`)
            expect(service.etcdAddress()).not.to.contain('hunter2')
          })
      })

      // the call then ends at its time limit too, as with an etcd that hangs, but no connection is ever made
      it('is false where a call ends at its limit and nothing takes a connection', async () => {
        sinon.stub(etcd3, 'Etcd3').callsFake(
          () =>
            ({
              maintenance: { status: sinon.stub().rejects(new etcd3.GRPCDeadlineExceededError('4 DEADLINE_EXCEEDED')) },
              close: sinon.stub(),
            }) as any,
        )
        const service = new KVStoreMigrationService({ ...mockConfig, etcd: { host: '127.0.0.1', port: 1 } })
        expect(await service.isEtcdAvailable()).to.equal(false)
      })

      it('should return false when etcd is not available', async () => {
        sinon.stub(etcd3, 'Etcd3').callsFake(
          () =>
            ({
              maintenance: { status: sinon.stub().rejects(new Error('unavailable')) },
              close: sinon.stub().resolves(),
            }) as any,
        )

        const service = new KVStoreMigrationService({
          etcd: { host: 'non-existent', port: 1, dialTimeout: 100 },
          redis: { host: 'localhost', port: 6379 },
        })

        const result = await service.isEtcdAvailable()
        expect(result).to.be.false
      })
    })

    describe('hasRedisData', () => {
      it('should return false when Redis connection fails', async () => {
        const service = new KVStoreMigrationService({
          etcd: { host: 'localhost', port: 2379 },
          redis: { host: 'non-existent', port: 1 },
        })

        const result = await service.hasRedisData()
        expect(result).to.be.false
      })
    })

    describe('migrate', () => {
      it('should return failure when etcd is not available', async () => {
        sinon.stub(etcd3, 'Etcd3').callsFake(
          () =>
            ({
              maintenance: { status: sinon.stub().rejects(new Error('unavailable')) },
              close: sinon.stub().resolves(),
            }) as any,
        )

        const service = new KVStoreMigrationService({
          etcd: { host: 'non-existent', port: 1, dialTimeout: 100 },
          redis: { host: 'localhost', port: 6379 },
        })

        const result = await service.migrate()
        expect(result.success).to.be.false
        expect(result.error).to.include('not available')
      })
    })

    describe('private methods', () => {
      it('takes an answer of any size from etcd: a long list of names or one large value must not stop the copy', async () => {
        const made = sinon.stub(etcd3, 'Etcd3').callsFake(() => ({ close: async () => {} }) as any)
        const service = new KVStoreMigrationService(mockConfig)
        sinon.stub(service as any, 'redisProvider').returns({ createClient: () => ({}) })

        await (service as any).connect()

        expect(made.firstCall.args[0]).to.deep.include({ grpcOptions: { 'grpc.max_receive_message_length': -1 } })
      })

      it('gives the list of names more time than one call, so that a slow etcd is still copied', async () => {
        let deadline = 0
        const etcd = fakeEtcd({ '/a': '1' })
        const list = etcd.getAll()
        const service = new KVStoreMigrationService(mockConfig)
        sinon.stub(service, 'isEtcdAvailable').resolves(true)
        sinon.stub(service as any, 'connect').callsFake(async () => {
          ;(service as any).etcdClient = {
            ...etcd,
            getAll: () => ({ ...list, options: (o: { deadline: number }) => ((deadline = o.deadline), list) }),
          }
          ;(service as any).redisClient = { get: async () => '1', set: async () => 'OK', eval: async () => 1, quit: async () => 'OK' }
        })
        sinon.stub(service as any, 'redisProvider').returns({ keyNamespace: '', createClient: () => ({}) })
        await service.migrate()
        expect(deadline - Date.now()).to.be.within(25_000, 30_000)
      })

      it('stops at the first read etcd does not answer, not once per key', async () => {
        const keys = Object.fromEntries(Array.from({ length: 50 }, (_, i) => [`/k${i}`, 'v']))
        let reads = 0
        const service = new KVStoreMigrationService(mockConfig)
        sinon.stub(service, 'isEtcdAvailable').resolves(true)
        sinon.stub(service as any, 'connect').callsFake(async () => {
          ;(service as any).etcdClient = fakeEtcd(keys, [], async () => {
            reads += 1
            throw new etcd3.GRPCDeadlineExceededError('4 DEADLINE_EXCEEDED: Deadline exceeded')
          })
          ;(service as any).redisClient = { get: async () => null, quit: async () => 'OK' }
        })
        sinon.stub(service as any, 'redisProvider').returns({ keyNamespace: '', createClient: () => ({}) })
        const result = await service.migrate()
        expect(reads).to.equal(1)
        expect(result.failedKeys).to.have.length(50)
        expect(result.success).to.equal(false)
      })

      describe('an etcd that takes calls and never answers', () => {
        let server: Http2Server
        let calls = 0
        const sessions = new Set<ServerHttp2Session>()
        const hanging = () =>
          new KVStoreMigrationService({
            ...mockConfig,
            etcd: { host: 'http://127.0.0.1', port: (server.address() as AddressInfo).port, callTimeout: 200 },
          })

        // The list's own 30 s, brought down to the length of a test. Not by a fake clock: the gRPC client reads the clock too.
        const shortenListLimit = () => {
          const { options } = etcd3.MultiRangeBuilder.prototype
          sinon.stub(etcd3.MultiRangeBuilder.prototype, 'options').callsFake(function (this: etcd3.MultiRangeBuilder, given) {
            return options.call(this, { ...given, deadline: Number(given?.deadline) - 29_500 })
          })
        }

        beforeEach(async () => {
          calls = 0
          server = createServer()
          server.on('session', (session) => sessions.add(session))
          server.on('stream', (stream) => {
            calls += 1
            stream.on('error', () => undefined)
          })
          await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
        })
        afterEach(() => {
          for (const session of sessions) session.destroy()
          sessions.clear()
          server.close()
        })

        // "not available" lets a start go on with what Redis holds: this etcd may hold settings Redis lacks
        it('is told apart from an etcd that is not there', async () => {
          const error = await hanging().isEtcdAvailable().then(() => undefined, (e: unknown) => e)
          expect(error).to.be.instanceOf(EtcdLost)
          expect(calls).to.be.greaterThan(0)
        }).timeout(5000)

        it('marks a copy that found it silent after the first status', async () => {
          const service = hanging()
          sinon.stub(service, 'isEtcdAvailable').resolves(true)
          sinon.stub(service as any, 'redisProvider').returns({ keyNamespace: '', createClient: () => ({ get: async () => null, quit: async () => 'OK' }) })
          shortenListLimit()
          const result = await service.migrate()
          expect(result.silent).to.be.instanceOf(EtcdLost)
        }).timeout(5000)

        it('marks a copy whose first status call found it silent', async () => {
          const result = await hanging().migrate()
          expect(result.silent).to.be.instanceOf(EtcdLost)
        }).timeout(5000)

        it('does not count as Redis being in use', async () => {
          const service = hanging()
          sinon.stub(service as any, 'redisSettings').resolves(['/a'])
          const error = await service.isRedisInUse().then(() => undefined, (e: unknown) => e)
          expect(error).to.be.instanceOf(EtcdLost)
        }).timeout(5000)

        it('ends the copy with an error', async () => {
          const service = hanging()
          sinon.stub(service, 'isEtcdAvailable').resolves(true)
          sinon.stub(service as any, 'redisProvider').returns({ keyNamespace: '', createClient: () => ({ get: async () => null, quit: async () => 'OK' }) })
          shortenListLimit()
          const result = await service.migrate()
          expect(result.success).to.equal(false)
          expect(result.error).to.equal('etcd did not list its keys: no answer within 30 s')
          expect(calls).to.be.greaterThan(0)
        }).timeout(5000)
      })

      it('disconnect should handle null clients', async () => {
        const service = new KVStoreMigrationService(mockConfig)
        // Both clients are null by default
        await (service as any).disconnect()
        // Should not throw
        expect((service as any).etcdClient).to.be.null
        expect((service as any).redisClient).to.be.null
      })
    })

    describe('keyPrefix handling', () => {
      it('should use default keyPrefix when not configured', () => {
        const configNoPrefix: MigrationConfig = {
          etcd: { host: 'localhost', port: 2379 },
          redis: { host: 'localhost', port: 6379 },
        }
        const service = new KVStoreMigrationService(configNoPrefix)
        expect((service as any).config.redis.keyPrefix).to.be.undefined
      })

      it('should use configured keyPrefix', () => {
        const configWithPrefix: MigrationConfig = {
          etcd: { host: 'localhost', port: 2379 },
          redis: { host: 'localhost', port: 6379, keyPrefix: 'custom:' },
        }
        const service = new KVStoreMigrationService(configWithPrefix)
        expect((service as any).config.redis.keyPrefix).to.equal('custom:')
      })
    })
  })

  describe('KVStoreMigrationService - private method coverage', () => {
    it('setMigrationCompleted should set flag key in Redis', async () => {
      const service = new KVStoreMigrationService(mockConfig)
      const mockRedisClient = { set: sinon.stub().resolves('OK') }
      ;(service as any).redisClient = mockRedisClient

      await (service as any).setMigrationCompleted()

      expect(mockRedisClient.set.calledOnce).to.be.true
      const [key, value] = mockRedisClient.set.firstCall.args
      expect(key).to.include('/migrations/etcd_to_redis')
      expect(value).to.equal('true')
    })

    it('publishCacheInvalidation should publish message to Redis channel', async () => {
      const service = new KVStoreMigrationService(mockConfig)
      const mockRedisClient = { publish: sinon.stub().resolves(1) }
      ;(service as any).redisClient = mockRedisClient

      await (service as any).publishCacheInvalidation()

      expect(mockRedisClient.publish.calledOnce).to.be.true
      const [channel, message] = mockRedisClient.publish.firstCall.args
      expect(channel).to.equal('pipeshub:cache:invalidate')
      expect(message).to.equal('__CLEAR_ALL__')
    })

    it('publishCacheInvalidation should handle errors gracefully', async () => {
      const service = new KVStoreMigrationService(mockConfig)
      const mockRedisClient = { publish: sinon.stub().rejects(new Error('Redis error')) }
      ;(service as any).redisClient = mockRedisClient

      // Should not throw
      await (service as any).publishCacheInvalidation()
    })

    it('connect should initialize both etcd and redis clients', async () => {
      const service = new KVStoreMigrationService(mockConfig)

      try {
        await (service as any).connect()
      } catch {
        // Connection may fail but clients should be set
      }

      // etcdClient and redisClient should be set (even if connections fail later)
      expect((service as any).etcdClient).to.not.be.null
      expect((service as any).redisClient).to.not.be.null

      // Cleanup
      try {
        await (service as any).disconnect()
      } catch {
        // Ignore cleanup errors
      }
    })

    it('disconnect should close and null out both clients', async () => {
      const service = new KVStoreMigrationService(mockConfig)
      const mockEtcd = { close: sinon.stub().resolves() }
      const mockRedis = { quit: sinon.stub().resolves() }
      ;(service as any).etcdClient = mockEtcd
      ;(service as any).redisClient = mockRedis

      await (service as any).disconnect()

      expect(mockEtcd.close.calledOnce).to.be.true
      expect(mockRedis.quit.calledOnce).to.be.true
      expect((service as any).etcdClient).to.be.null
      expect((service as any).redisClient).to.be.null
    })

    it('migrate should handle overall exception and return failure', async () => {
      const service = new KVStoreMigrationService(mockConfig)

      sinon.stub(service, 'isEtcdAvailable').resolves(true)
      sinon.stub(service as any, 'connect').rejects(new Error('Connection refused'))

      const result = await service.migrate()

      expect(result.success).to.be.false
      expect(result.error).to.include('Connection refused')
    })

    it('migrate should handle null values by skipping keys', async () => {
      const service = new KVStoreMigrationService(mockConfig)

      sinon.stub(service, 'isEtcdAvailable').resolves(true)
      sinon.stub(service as any, 'connect').resolves()
      sinon.stub(service as any, 'disconnect').resolves()

      const mockGetAll = { options: sinon.stub().returnsThis(), keys: sinon.stub().resolves(['key1']) }
      const mockGet = { string: sinon.stub().resolves(null), exec: sinon.stub().resolves({ kvs: [] }) }
      ;(service as any).etcdClient = {
        getAll: sinon.stub().returns(mockGetAll),
        get: sinon.stub().returns(mockGet),
        close: sinon.stub().resolves(),
      }
      ;(service as any).redisClient = {
        get: sinon.stub().resolves(null),
        set: sinon.stub().resolves('OK'),
        eval: sinon.stub().resolves(1),
        quit: sinon.stub().resolves(),
      }

      const result = await service.migrate()

      expect(result.skippedKeys).to.include('key1')
      expect(result.migratedKeys).to.be.empty
    })

    it('migrate should handle per-key errors', async () => {
      const service = new KVStoreMigrationService(mockConfig)

      sinon.stub(service, 'isEtcdAvailable').resolves(true)
      sinon.stub(service as any, 'connect').resolves()
      sinon.stub(service as any, 'disconnect').resolves()

      const mockGetAll = { options: sinon.stub().returnsThis(), keys: sinon.stub().resolves(['key1']) }
      const failed = new Error('etcd read error')
      const mockGet = { string: sinon.stub().rejects(failed), exec: sinon.stub().rejects(failed) }
      ;(service as any).etcdClient = {
        getAll: sinon.stub().returns(mockGetAll),
        get: sinon.stub().returns(mockGet),
        close: sinon.stub().resolves(),
      }
      ;(service as any).redisClient = {
        get: sinon.stub().resolves(null),
        set: sinon.stub().resolves('OK'),
        eval: sinon.stub().resolves(1),
        quit: sinon.stub().resolves(),
      }

      const result = await service.migrate()

      expect(result.failedKeys).to.include('key1')
      expect(result.success).to.be.false
    })

    it('migrate should successfully migrate keys and set flag', async () => {
      const service = new KVStoreMigrationService(mockConfig)

      sinon.stub(service, 'isEtcdAvailable').resolves(true)
      sinon.stub(service as any, 'connect').resolves()
      sinon.stub(service as any, 'disconnect').resolves()
      sinon.stub(service as any, 'setMigrationCompleted').resolves()
      sinon.stub(service as any, 'publishCacheInvalidation').resolves()

      const mockGetAll = { options: sinon.stub().returnsThis(), keys: sinon.stub().resolves(['key1', 'key2']) }
      ;(service as any).etcdClient = {
        getAll: sinon.stub().returns(mockGetAll),
        get: sinon.stub().returns({ string: sinon.stub().resolves('value'), exec: sinon.stub().resolves({ kvs: [{ value: Buffer.from('value'), lease: '0' }] }) }),
        close: sinon.stub().resolves(),
      }
      ;(service as any).redisClient = {
        get: sinon.stub().resolves(null),
        set: sinon.stub().resolves('OK'),
        eval: sinon.stub().resolves(1),
        quit: sinon.stub().resolves(),
      }

      const result = await service.migrate()

      expect(result.success).to.be.true
      expect(result.migratedKeys).to.have.lengthOf(2)
      expect(result.failedKeys).to.be.empty
    })

    for (const [name, options, flagged] of [
      // no record says the settings are in etcd: as before, an empty etcd is not asked again over newer Redis settings
      ['sets the completed flag when etcd held no keys', undefined, true],
      // the record does: nothing was copied, and the next start must try again
      ['does not set it for an empty etcd that must hold the settings', { markEmpty: false }, false],
    ] as const)
      it(`migrate ${name}`, async () => {
        const service = new KVStoreMigrationService(mockConfig)

        sinon.stub(service, 'isEtcdAvailable').resolves(true)
        sinon.stub(service as any, 'connect').resolves()
        sinon.stub(service as any, 'disconnect').resolves()
        sinon.stub(service as any, 'publishCacheInvalidation').resolves()
        const flag = sinon.stub(service as any, 'setMigrationCompleted').resolves()
        ;(service as any).redisClient = { get: async () => null }
        ;(service as any).etcdClient = {
          getAll: sinon.stub().returns({ options: sinon.stub().returnsThis(), keys: sinon.stub().resolves([]) }),
        }

        const result = await service.migrate(options)

        expect(result.success).to.be.true
        expect(flag.called).to.equal(flagged)
      })

    it('migrate should use default keyPrefix when not configured', async () => {
      const configNoPrefix: MigrationConfig = {
        etcd: { host: 'localhost', port: 2379 },
        redis: { host: 'localhost', port: 6379 },
      }
      const service = new KVStoreMigrationService(configNoPrefix)

      sinon.stub(service, 'isEtcdAvailable').resolves(true)
      sinon.stub(service as any, 'connect').resolves()
      sinon.stub(service as any, 'disconnect').resolves()
      sinon.stub(service as any, 'setMigrationCompleted').resolves()
      sinon.stub(service as any, 'publishCacheInvalidation').resolves()

      const mockSetStub = sinon.stub().resolves('OK')
      const mockGetAll = { options: sinon.stub().returnsThis(), keys: sinon.stub().resolves(['key1']) }
      ;(service as any).etcdClient = {
        getAll: sinon.stub().returns(mockGetAll),
        get: sinon.stub().returns({ string: sinon.stub().resolves('val'), exec: sinon.stub().resolves({ kvs: [{ value: Buffer.from('val'), lease: '0' }] }) }),
        close: sinon.stub().resolves(),
      }
      ;(service as any).redisClient = {
        get: sinon.stub().resolves(null),
        set: mockSetStub,
        eval: sinon.stub().resolves(1),
        quit: sinon.stub().resolves(),
      }

      await service.migrate()

      expect(mockSetStub.firstCall.args[0]).to.include('pipeshub:kv:key1')
    })
  })

  describe('a late or repeated copy cannot overwrite Redis', () => {
    const flag = `pipeshub:kv:${MIGRATION_FLAG_KEY}`
    const a = 'pipeshub:kv:/a'
    const b = 'pipeshub:kv:/b'
    interface Hooks {
      beforeRead?: () => Promise<void>
      beforeSet?: (key: string) => Promise<void>
      beforeGet?: (key: string) => Promise<void>
      leased?: readonly string[]
    }
    // one Redis and one etcd for every start, with the few commands the copy uses
    const start = (data: Map<string, string>, etcd: Record<string, string>, hooks: Hooks = {}) => {
      const service = new KVStoreMigrationService(mockConfig)
      sinon.stub(service, 'isEtcdAvailable').resolves(true)
      sinon.stub(service as any, 'connect').callsFake(async () => {
        ;(service as any).redisClient = {
          get: async (k: string) => (await hooks.beforeGet?.(k), data.get(k) ?? null),
          set: async (k: string, v: string, ...options: unknown[]) => {
            await hooks.beforeSet?.(k)
            if (options.includes('NX') && data.has(k)) return null
            data.set(k, v)
            return 'OK'
          },
          eval: marking(data),
          publish: async () => 0,
          quit: async () => 'OK',
        }
        ;(service as any).etcdClient = fakeEtcd(etcd, hooks.leased, hooks.beforeRead)
      })
      return service
    }
    const once = (run: () => Promise<void>) => {
      let done = false
      return async () => {
        if (done) return
        done = true
        await run()
      }
    }

    // etcd lists the name of a key it no longer gives: gone, or under a lease, between the listing and the read
    it('copies nothing where the required key is listed and gives no value', async () => {
      const data = new Map<string, string>()
      const result = await start(data, { '/a': '1', '/required': 'x' }, { leased: ['/required'] }).migrate({
        requires: '/required',
      })
      expect(result.success).to.equal(true)
      expect([...data]).to.deep.equal([])
    })

    it('does not count the copy as done where the required key goes away while it runs', async () => {
      const data = new Map<string, string>()
      const etcd: Record<string, string> = { '/a': '1', '/required': 'x' }
      let reads = 0
      const result = await start(data, etcd, {
        beforeRead: async () => {
          // gone once the copy itself comes to read it: after the check and the two reads of the first pass
          if (++reads === 4) delete etcd['/required']
        },
      }).migrate({ requires: '/required' })
      expect(result.success).to.equal(false)
      expect(result.error).to.contain('/required')
      expect(data.get(flag)).not.to.equal('true')
    })

    // there are three reads of it, and it may be gone at any: only what Redis holds says whether the copy is whole
    for (const [when, at] of [['the first pass', 2], ['the write', 3]] as const) {
      it(`does not count the copy as done where the required key is gone by ${when}`, async () => {
        const data = new Map<string, string>()
        const etcd: Record<string, string> = { '/a': '1', '/required': 'x' }
        let reads = 0
        const result = await start(data, etcd, {
          beforeRead: async () => {
            // the check reads it first; then /a and it in the first pass, or the other way round
            if (++reads >= at) delete etcd['/required']
          },
        }).migrate({ requires: '/required' })
        expect(result.success).to.equal(false)
        expect(result.error).to.contain('/required')
        expect(data.get(flag)).not.to.equal('true')
      })
    }

    it('names etcd and the way on where it stops answering at the check of the required key', async () => {
      const data = new Map<string, string>()
      const result = await start(data, { '/required': 'x' }, {
        beforeRead: async () => {
          throw new Error('14 UNAVAILABLE')
        },
      }).migrate({ requires: '/required' })
      expect(result.success).to.equal(false)
      expect(result.error).to.contain('etcd stopped answering').and.contain('ETCD_URL')
      expect([...data]).to.deep.equal([])
    })

    it('writes nothing, and names the keys, where Redis holds other values', async () => {
      const data = new Map([[a, 'saved in Redis']])
      const result = await start(data, { '/a': 'etcd', '/b': '2' }).migrate()
      expect(result.success).to.equal(false)
      expect(result.conflicts).to.deep.equal(['/a'])
      expect(result.error).to.contain('/a').and.contain('pipeshub:kv:').and.contain('ETCD_URL')
      expect([...data]).to.deep.equal([[a, 'saved in Redis']])
    })

    it('says that the comparison is not complete where etcd stops answering after a conflict', async () => {
      const etcd = Object.fromEntries(['/a', '/b', '/c', '/d'].map((key) => [key, 'etcd']))
      let reads = 0
      const result = await start(new Map([[a, 'newer']]), etcd, {
        beforeRead: async () => {
          if (++reads > 2) throw new etcd3.GRPCDeadlineExceededError('4 DEADLINE_EXCEEDED')
        },
      }).migrate()
      expect(result.conflicts).to.deep.equal(['/a'])
      expect(result.error)
        .to.contain('2 more key(s) could not be read from etcd')
        .and.contain('at least 1 of the keys')
    })

    it('counts the keys as they are where every one was compared', async () => {
      const { error } = await start(new Map([[a, 'newer']]), { '/a': 'etcd', '/b': 'etcd' }).migrate()
      expect(error).to.contain('Redis also lacks 1 of the keys').and.not.contain('could not be read')
    })

    // more names than one call takes as arguments
    for (const [name, readable] of [['read', 0], ['copied', 130_000]] as const)
      it(`reports every key that was not ${name}, however many`, async () => {
        const etcd = Object.fromEntries(Array.from({ length: 130_000 }, (_, i) => [`/k/${String(i)}`, 'v']))
        const service = start(new Map(), etcd)
        const line = sinon.stub(Logger.prototype, 'error')
        let reads = 0
        // one answer for every key: this test is about how many there are, and has to end on a busy machine
        const answer = Promise.resolve({ kvs: [{ value: Buffer.from('v'), lease: '0' }] })
        const real = {
          ...fakeEtcd(etcd),
          get: () => ({
            exec: () =>
              ++reads > readable ? Promise.reject(new etcd3.GRPCDeadlineExceededError('4 DEADLINE_EXCEEDED')) : answer,
          }),
        }
        const connect = (service as any).connect
        connect.callsFake(async () => {
          ;(service as any).redisClient = { get: async () => null, eval: async () => 1, quit: async () => 'OK' }
          ;(service as any).etcdClient = real
        })
        const result = await service.migrate()
        expect(result.failedKeys).to.have.length(130_000)
        expect(result.error).to.contain('130000 key(s) could not be copied')
        const [message, fields] = line.firstCall.args as [string, Record<string, unknown>]
        expect(message).to.equal(`etcd stopped answering: the remaining keys were not ${name}`)
        expect(fields).to.include({ key: '/k/0', remaining_keys: 130_000 })
      }).timeout(20_000)

    // Compose sets ETCD_URL itself, so "remove it" alone is advice some installs cannot follow
    for (const [when, requires] of [['while the required key is read', '/a'], ['in the first pass', undefined]] as const)
      it(`marks a copy that lost etcd ${when}`, async () => {
        const service = start(new Map(), { '/a': '1' }, {
          beforeRead: async () => {
            throw new etcd3.GRPCDeadlineExceededError('4 DEADLINE_EXCEEDED')
          },
        })
        const result = await service.migrate(requires === undefined ? {} : { requires })
        expect(result.success).to.equal(false)
        expect(result.silent).to.be.instanceOf(EtcdLost)
      })

    it('marks a copy that lost etcd while writing', async () => {
      let reads = 0
      const service = start(new Map(), { '/a': '1' }, {
        beforeRead: async () => {
          if (++reads > 1) throw new etcd3.GRPCDeadlineExceededError('4 DEADLINE_EXCEEDED')
        },
      })
      const result = await service.migrate()
      expect(reads).to.equal(2)
      expect(result.silent).to.be.instanceOf(EtcdLost)
    })

    it('does not blame etcd for a key that Redis failed to give', async () => {
      const data = new Map([[a, 'newer']])
      const service = start(data, { '/a': 'etcd', '/b': '2', '/c': '3' }, {
        beforeGet: async (k) => {
          if (k === b) throw new Error('LOADING Redis is loading the dataset in memory')
        },
      })
      const { error } = await service.migrate()
      expect(error)
        .to.contain('1 more key(s) could not be read from Redis')
        .and.contain('at least 1 of the keys')
        .and.not.contain('could not be read from etcd')
    })

    it('says how to keep Redis in every kind of install', async () => {
      const { error } = await start(new Map([[a, 'newer']]), { '/a': 'etcd' }).migrate()
      expect(error).to.contain('stop etcd').and.contain('kv-etcd').and.contain('etcd.enabled=false').and.contain('ETCD_URL')
    })

    it('logs every differing key once, names only, and names the first 20 in the message', async () => {
      const names = Array.from({ length: 300 }, (_, i) => `/k/${i}`)
      const data = new Map(names.map((n) => [`pipeshub:kv:${n}`, `redis-value-${n}`]))
      const service = start(data, Object.fromEntries(names.map((n) => [n, `etcd-value-${n}`])))
      const log = sinon.stub(Logger.prototype, 'error')
      const result = await service.migrate()

      const listed = log.getCalls().filter((c) => (c.args[1] as any)?.names)
      expect(listed).to.have.lengthOf(1)
      expect((listed[0]!.args[1] as any).names).to.deep.equal(names)
      expect(JSON.stringify(log.args)).to.not.contain('-value-')
      expect(result.error).to.contain('300 key(s)').and.contain('/k/19').and.not.contain('/k/20,')
    })

    it('says how many etcd keys Redis lacks, which keeping Redis would leave out', async () => {
      const result = await start(new Map([[a, 'newer']]), { '/a': 'etcd', '/b': '2', '/c': '3' }).migrate()
      expect(result.error).to.contain('lacks 2 of the keys etcd holds')
    })

    it('counts only the keys still missing when a difference shows up while writing', async () => {
      const data = new Map<string, string>()
      const result = await start(data, { '/a': '1', '/b': '2' }, {
        beforeSet: async (k) => {
          if (k === a) data.set(a, 'written meanwhile')
        },
      }).migrate()
      expect(result.conflicts).to.deep.equal(['/a'])
      expect(result.error).to.contain('lacks 0 of the keys etcd holds')
    })

    it('does not count a key etcd no longer holds as one Redis lacks', async () => {
      const data = new Map<string, string>()
      const etcd: Record<string, string> = { '/a': '1', '/b': '2' }
      const result = await start(data, etcd, {
        beforeSet: async (k) => {
          if (k !== a) return
          data.set(a, 'written meanwhile')
          delete etcd['/b']
        },
      }).migrate()
      expect(result.conflicts).to.deep.equal(['/a'])
      expect(result.skippedKeys).to.deep.equal(['/b'])
      expect(result.error).to.contain('lacks 0 of the keys etcd holds')
    })

    it('says which keys were not copied when etcd stops answering between the writes, and copies the rest next time', async () => {
      const data = new Map<string, string>()
      const etcd = { '/a': '1', '/b': '2' }
      let reads = 0
      const result = await start(data, etcd, {
        beforeRead: async () => {
          if (++reads === 4) throw new Error('etcd went away')
        },
      }).migrate()
      expect(result.success).to.equal(false)
      expect(result.error).to.contain('1 key(s) could not be copied').and.contain('/b').and.contain('Start again')
      expect([...data.keys()].sort()).to.deep.equal([a, flag])
      expect(data.get(flag)).to.equal('copying')

      expect(await start(data, etcd).migrate()).to.include({ success: true })
      expect(data.get(b)).to.equal('2')
      expect(data.get(flag)).to.equal('true')
    })

    it('finishes a copy that stopped part way, counting the keys Redis already holds', async () => {
      const data = new Map([[a, '1']])
      const result = await start(data, { '/a': '1', '/b': '2' }).migrate()
      expect(result.success).to.equal(true)
      expect(result.migratedKeys.sort()).to.deep.equal(['/a', '/b'])
      expect(data.get(b)).to.equal('2')
      expect(data.get(flag)).to.equal('true')
    })

    it('counts a key another start wrote first, with the same value, as copied', async () => {
      const data = new Map<string, string>()
      const result = await start(data, { '/a': '1' }, {
        beforeSet: async (k) => {
          if (k === a) data.set(a, '1')
        },
      }).migrate()
      expect(result).to.include({ success: true })
      expect(result.conflicts).to.equal(undefined)
      expect(result.migratedKeys).to.deep.equal(['/a'])
    })

    it('keeps a setting saved while it was stalled before its write', async () => {
      const data = new Map<string, string>()
      const etcd = { '/a': 'etcd' }
      const other = once(async () => {
        await start(data, etcd).migrate()
        data.set(a, 'saved since')
      })
      const late = await start(data, etcd, { beforeSet: other }).migrate()
      expect(data.get(a)).to.equal('saved since')
      expect(late.success).to.equal(true)
      expect(late.conflicts).to.equal(undefined)
    })

    it('does not bring back a setting deleted after another start copied', async () => {
      const data = new Map<string, string>()
      const etcd = { '/a': 'etcd', '/b': '2' }
      const other = once(async () => {
        await start(data, etcd).migrate()
        data.delete(b)
      })
      const late = await start(data, etcd, { beforeRead: other }).migrate()
      expect(late.success).to.equal(true)
      expect(data.has(b)).to.equal(false)
    })

    it('does not say copied when Redis did not acknowledge the completed flag', async () => {
      const data = new Map<string, string>()
      const result = await start(data, { '/a': '1' }, {
        beforeSet: async (k) => {
          if (k === flag) throw new Error('READONLY')
        },
      }).migrate()
      expect(result.success).to.equal(false)
      expect(result.error).to.contain('READONLY')
      expect(data.get(flag)).to.equal('copying')
    })

    it('keeps the generated key Redis made, and calls it no conflict', async () => {
      const name = GENERATED_KEYS[0]!
      const data = new Map([[`pipeshub:kv:${name}`, 'made on Redis']])
      const result = await start(data, { '/a': '1', [name]: 'made on etcd' }).migrate()
      expect(result.success).to.equal(true)
      expect(result.conflicts).to.equal(undefined)
      expect(data.get(`pipeshub:kv:${name}`)).to.equal('made on Redis')
    })

    it('names the generated keys of the shared contract', () => {
      const contract = JSON.parse(
        readFileSync(join(__dirname, '../../../../../../../contracts/deployment/generated-keys.json'), 'utf8'),
      ) as { creates: { generated?: string }[] }
      expect(contract.creates.flatMap((c) => c.generated ?? [])).to.deep.equal([...GENERATED_KEYS])
    })

    it('asks etcd for names only: all values in one answer can pass the 4 MiB a client takes', async () => {
      const data = new Map<string, string>()
      const result = await start(data, { '/a': '1' }).migrate()
      expect(result.error).to.equal(undefined)
      expect(data.get(a)).to.equal('1')
    })

    it('fails, writing nothing, when etcd cannot list its keys', async () => {
      const data = new Map<string, string>()
      const service = start(data, { '/a': '1' })
      ;(service as any).connect.callsFake(async () => {
        ;(service as any).redisClient = { quit: async () => 'OK' }
        ;(service as any).etcdClient = {
          getAll: () => ({ options() { return this }, keys: async () => Promise.reject(new Error('etcd went away')) }),
          close: async () => {},
        }
      })
      const result = await service.migrate()
      expect(result).to.include({ success: false, error: 'etcd did not list its keys: etcd went away' })
      expect(data.size).to.equal(0)
    })

    it('copies no key that has a lease: without its expiry it would stay for good', async () => {
      const data = new Map<string, string>()
      const result = await start(data, { '/a': '1', '/lease': 'x' }, { leased: ['/lease'] }).migrate()
      expect(result.success).to.equal(true)
      expect([...data.keys()].sort()).to.deep.equal([a, flag])
    })

    it('keeps no values while it copies: each is read again just before it is written', async () => {
      const data = new Map<string, string>()
      const etcd: Record<string, string> = { '/a': '1', '/b': '2', '/c': '3' }
      const result = await start(data, etcd, {
        beforeSet: once(async () => {
          etcd['/b'] = 'changed'
          delete etcd['/c']
        }),
      }).migrate()
      expect(result.success).to.equal(true)
      expect(data.get(b)).to.equal('changed')
      expect(result.skippedKeys).to.deep.equal(['/c'])
    })

    for (const [when, failing] of [['a value', 2], ['the first value', 1]] as const) {
      it(`does not compare, rather than fail or call it equal, when etcd stops answering at ${when}`, async () => {
        let reads = 0
        const service = start(new Map([[a, '1'], [b, '2']]), { '/a': '1', '/b': '2' }, {
          beforeRead: async () => {
            if (++reads === failing) throw new Error('etcd went away')
          },
        })
        sinon.stub(service as any, 'redisSettings').resolves(['/a', '/b'])
        expect(await service.differencesFromEtcd()).to.be.instanceOf(EtcdLost).with.property('message').that.contains('etcd went away')
      })

      it(`does not take Redis to be in use when etcd stops answering at ${when}: the copy would be skipped`, async () => {
        let reads = 0
        const service = start(new Map([[a, '1'], [b, '2']]), { '/a': '1', '/b': '2' }, {
          beforeRead: async () => {
            if (++reads === failing) throw new Error('etcd went away')
          },
        })
        sinon.stub(service as any, 'redisSettings').resolves(['/a', '/b'])
        const failed = await service.isRedisInUse().then(String, (error: Error) => error.message)
        expect(failed).to.contain('etcd stopped answering').and.contain('etcd went away')
      })
    }

    it('does not hide a Redis that stops answering during the comparison', async () => {
      const service = start(new Map(), { '/a': '1' })
      sinon.stub(service as any, 'redisSettings').resolves(['/a'])
      ;(service as any).connect.callsFake(async () => {
        ;(service as any).etcdClient = fakeEtcd({ '/a': '1' })
        ;(service as any).redisClient = {
          get: async () => Promise.reject(new Error('Redis went away')),
          quit: async () => 'OK',
        }
      })
      const failed = await service.differencesFromEtcd().then(() => null, (error: Error) => error.message)
      expect(failed).to.equal('Redis went away')
    })

    it('marks the copy before its first write, and says true when it is done', async () => {
      const data = new Map<string, string>()
      const seen: (string | undefined)[] = []
      await start(data, { '/a': '1', '/b': '2' }, {
        beforeSet: async (k) => {
          if (k !== flag) seen.push(data.get(flag))
        },
      }).migrate()
      expect(seen).to.deep.equal(['copying', 'copying'])
      expect(data.get(flag)).to.equal('true')
    })

    it('lets two starts copy at once, both ending well', async () => {
      const data = new Map<string, string>()
      const etcd = { '/a': '1', '/b': '2' }
      let second: MigrationResult | undefined
      let during: string | undefined
      const other = once(async () => {
        during = data.get(flag)
        second = await start(data, etcd).migrate()
      })
      const first = await start(data, etcd, { beforeSet: other }).migrate()
      expect(during).to.equal('copying')
      expect([first.success, second?.success]).to.deep.equal([true, true])
      expect(data.get(flag)).to.equal('true')
    })

    it('keeps the mark where it stops on differing keys, and names the flag as the way to keep Redis', async () => {
      const data = new Map([[flag, 'copying'], [a, 'other']])
      const result = await start(data, { '/a': '1', '/b': '2' }).migrate()
      expect(result.conflicts).to.deep.equal(['/a'])
      expect(data.get(flag)).to.equal('copying')
      expect(result.error)
        .to.contain(`docker compose exec redis redis-cli SET '${flag}' true`)
        .and.contain(`redis-cli SET "${flag}" true`)
        .and.not.contain('stop etcd')
        .and.not.contain('ETCD_URL')
    })

    it('says to stop etcd where no mark stands: that start wrote nothing', async () => {
      const result = await start(new Map([[a, 'other']]), { '/a': '1', '/b': '2' }).migrate()
      expect(result.error).to.contain('stop etcd').and.not.contain('redis-cli')
    })

    it('says true once differing keys were removed and the copy runs to its end', async () => {
      const data = new Map([[flag, 'copying'], [a, '1'], [b, '2']])
      expect(await start(data, { '/a': '1', '/b': '2' }).migrate({ markEmpty: false })).to.include({ success: true })
      expect(data.get(flag)).to.equal('true')
    })

    for (const [name, emptied] of [['all of them', ['/a', '/b']], ['the only missing one', ['/b']]] as const)
      it(`does not count etcd as copied when it has lost ${name} before they were written`, async () => {
        const data = new Map<string, string>(emptied.length === 1 ? [[a, '1']] : [])
        const etcd: Record<string, string> = { '/a': '1', '/b': '2' }
        let reads = 0
        const result = await start(data, etcd, {
          beforeRead: async () => {
            if (++reads === 3) for (const k of emptied) delete etcd[k]
          },
        }).migrate()
        expect(result.success).to.equal(false)
        expect(result.error).to.contain('no longer holds')
        expect(data.get(flag)).to.equal('copying')
      })

    it('does not count an empty etcd as copied over the mark of a copy', async () => {
      const data = new Map([[flag, 'copying']])
      const result = await start(data, {}).migrate()
      expect(result.success).to.equal(false)
      expect(result.error).to.contain('was not finished').and.contain(flag)
      expect(data.get(flag)).to.equal('copying')
    })

    it('names the move code for that mark where the record says etcd, not the flag alone', async () => {
      const result = await start(new Map([[flag, 'copying']]), {}).migrate({ markEmpty: false, moveCode: 'move-0123456789' })
      expect(result.error).to.contain('PIPESHUB_STORES_CHANGE=move-0123456789')
      expect(result.error).not.to.contain('to true')
    })

    it('names no kind of code where keeping Redis would leave it without the signing secrets', async () => {
      const result = await start(new Map([[a, 'other']]), { '/a': '1', '/services/secretKeys': 's' }).migrate({
        requires: '/services/secretKeys',
      })
      expect(result.error).to.contain('Redis has no /services/secretKeys').and.contain('PIPESHUB_STORES_CHANGE code')
      expect(result.error).not.to.contain('empty-')
    })

    it('stops reading etcd at its first failure while writing, and names every key left', async () => {
      let reads = 0
      const result = await start(new Map(), { '/a': '1', '/b': '2', '/c': '3' }, {
        beforeRead: async () => {
          if (++reads >= 4) throw new Error('etcd went away')
        },
      }).migrate()
      expect(reads).to.equal(4)
      expect(result.failedKeys).to.deep.equal(['/a', '/b', '/c'])
    })

    it('does not say keys were not copied when another start has finished meanwhile', async () => {
      const data = new Map<string, string>()
      let reads = 0
      const result = await start(data, { '/a': '1' }, {
        beforeRead: async () => {
          if (++reads !== 2) return
          data.set(flag, 'true')
          throw new Error('etcd went away')
        },
      }).migrate()
      expect(result).to.include({ success: true })
    })

    it('keeps its result when the Redis client cannot be closed', async () => {
      const data = new Map<string, string>()
      const service = start(data, { '/a': '1' })
      const connect = (service as any).connect
      connect.callsFake(async () => {
        ;(service as any).etcdClient = fakeEtcd({ '/a': '1' })
        ;(service as any).redisClient = {
          get: async (k: string) => data.get(k) ?? null,
          set: async (k: string, v: string) => (data.set(k, v), 'OK'),
          eval: marking(data),
          publish: async () => 0,
          quit: async () => Promise.reject(new Error('Connection is closed.')),
        }
      })
      expect(await service.migrate()).to.include({ success: true })
    })

    it('writes nothing when a key cannot be read', async () => {
      const data = new Map<string, string>()
      let reads = 0
      const result = await start(data, { '/a': '1', '/b': '2' }, {
        beforeRead: async () => {
          if (++reads === 2) throw new Error('etcd went away')
        },
      }).migrate()
      expect(result.success).to.equal(false)
      expect(result.failedKeys).to.deep.equal(['/b'])
      expect(data.size).to.equal(0)
    })
  })

  describe('REDIS_KEY_NAMESPACE', () => {
    const before = process.env.REDIS_KEY_NAMESPACE
    const old = `pipeshub:kv:${MIGRATION_FLAG_KEY}`
    const flag = `ns:${old}`
    beforeEach(() => {
      process.env.REDIS_KEY_NAMESPACE = 'ns'
    })
    afterEach(() => {
      if (before === undefined) delete process.env.REDIS_KEY_NAMESPACE
      else process.env.REDIS_KEY_NAMESPACE = before
    })

    const published: string[] = []
    const redisOf = (data: Map<string, string>, forbidOld = false) => ({
      get: async (k: string) => {
        if (forbidOld && !k.startsWith('ns:')) throw new Error('NOPERM no permissions to access a key')
        return data.get(k) ?? null
      },
      set: async (k: string, v: string, ...options: unknown[]) => {
        if (options.includes('NX') && data.has(k)) return null
        data.set(k, v)
        return 'OK'
      },
      eval: marking(data),
      publish: async (channel: string) => published.push(channel),
      quit: async () => 'OK',
    })
    const start = (data: Map<string, string>, etcd: Record<string, string>, forbidOld = false) => {
      const service = new KVStoreMigrationService(mockConfig)
      sinon.stub(service, 'isEtcdAvailable').resolves(true)
      sinon.stub(service as any, 'redisProvider').returns({
        keyNamespace: process.env.REDIS_KEY_NAMESPACE ?? '',
        createClient: () => redisOf(data, forbidOld),
      })
      sinon.stub(service as any, 'connect').callsFake(async () => {
        ;(service as any).redisClient = redisOf(data, forbidOld)
        ;(service as any).etcdClient = fakeEtcd(etcd)
      })
      return service
    }

    it('copies the keys, the flag and the cache message into the namespace the app reads', async () => {
      published.length = 0
      const data = new Map<string, string>()
      const service = start(data, { '/a': '1' })
      expect((await service.migrate()).success).to.equal(true)
      expect([...data.keys()].sort()).to.deep.equal(['ns:pipeshub:kv:/a', flag])
      expect(published).to.deep.equal(['ns:pipeshub:cache:invalidate'])
      expect(await service.isMigrationCompleted()).to.equal(true)
    })

    it('names the namespaced keys where Redis differs', async () => {
      const result = await start(new Map([['ns:pipeshub:kv:/a', 'newer']]), { '/a': '1' }).migrate()
      expect(result.error).to.contain('under ns:pipeshub:kv:')
    })

    it('leaves the keys and the flag outside the namespace alone', async () => {
      const data = new Map([[old, 'true'], ['pipeshub:kv:/a', 'theirs']])
      const result = await start(data, { '/a': 'mine' }).migrate()
      expect(result.success).to.equal(true)
      expect(data.get('pipeshub:kv:/a')).to.equal('theirs')
      expect(data.get('ns:pipeshub:kv:/a')).to.equal('mine')
    })

    for (const [name, data, namespace, expected] of [
      ['an earlier copy left its flag outside the namespace', [[old, 'true']], 'ns', true],
      ['the namespace has its own flag', [[old, 'true'], [flag, 'true']], 'ns', false],
      ['no earlier copy ran', [], 'ns', false],
      ['there is no namespace', [[old, 'true']], '', false],
    ] as const)
      it(`copiedOutsideNamespace is ${expected} when ${name}`, async () => {
        process.env.REDIS_KEY_NAMESPACE = namespace
        const service = start(new Map(data as readonly (readonly [string, string])[]), {})
        expect(await service.copiedOutsideNamespace()).to.equal(expected)
      })

    it('copiedOutsideNamespace is unknown for a Redis user that may not read outside its namespace', async () => {
      expect(await start(new Map([[old, 'true']]), {}, true).copiedOutsideNamespace()).to.equal('unknown')
    })
  })

  describe('checkAndMigrateIfNeeded', () => {
    it('should be exported as a function', () => {
      expect(checkAndMigrateIfNeeded).to.be.a('function')
    })

    it('should return null when migration already completed', async () => {
      // Stub the prototype methods to simulate a completed migration
      const isMigrationCompletedStub = sinon.stub(
        KVStoreMigrationService.prototype,
        'isMigrationCompleted',
      ).resolves(true)

      const result = await checkAndMigrateIfNeeded(mockConfig)
      expect(result).to.be.null
      expect(isMigrationCompletedStub.calledOnce).to.be.true
    })

    it('should return null when etcd is not available and migration not completed', async () => {
      sinon.stub(
        KVStoreMigrationService.prototype,
        'isMigrationCompleted',
      ).resolves(false)

      sinon.stub(
        KVStoreMigrationService.prototype,
        'isEtcdAvailable',
      ).resolves(false)

      const result = await checkAndMigrateIfNeeded(mockConfig)
      expect(result).to.be.null
    })

    it('should call migrate when etcd is available and migration not completed', async () => {
      sinon.stub(
        KVStoreMigrationService.prototype,
        'isMigrationCompleted',
      ).resolves(false)

      sinon.stub(
        KVStoreMigrationService.prototype,
        'isEtcdAvailable',
      ).resolves(true)

      const mockMigrationResult: MigrationResult = {
        success: true,
        migratedKeys: ['key1'],
        failedKeys: [],
        skippedKeys: [],
      }

      sinon.stub(
        KVStoreMigrationService.prototype,
        'migrate',
      ).resolves(mockMigrationResult)

      const result = await checkAndMigrateIfNeeded(mockConfig)
      expect(result).to.deep.equal(mockMigrationResult)
    })
  })
})
