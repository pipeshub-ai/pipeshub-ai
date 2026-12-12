import { expect } from 'chai'
import { MongoUnitOfWork, mapMongoError, sessionOf } from '../../../src/libs/repositories/mongo'
import { UniqueConstraintError, VersionConflictError, isRetryableStoreError } from '../../../src/libs/repositories/errors'
import { GatewayTimeoutError } from '../../../src/libs/errors/http.errors'
import mongoose from 'mongoose'

describe('Mongo repository seam', () => {
  describe('mapMongoError', () => {
    it('maps 11000 to UniqueConstraintError with the key names only', () => {
      const e = mapMongoError({ code: 11000, keyPattern: { orgId: 1, name: 1 }, keyValue: { name: 'secret@x.com' } }) as UniqueConstraintError
      expect(e).to.be.instanceOf(UniqueConstraintError)
      expect(e.statusCode).to.equal(409)
      expect(e.metadata).to.deep.equal({ key: 'orgId,name' })
    })
    it('maps a mongoose VersionError', () => {
      expect(mapMongoError({ name: 'VersionError' })).to.be.instanceOf(VersionConflictError)
    })
    it('passes anything else through unchanged', () => {
      const e = new Error('x')
      expect(mapMongoError(e)).to.equal(e)
      expect(mapMongoError(null)).to.equal(null)
    })

    const { MongoServerError, MongoWriteConcernError, MongoOperationTimeoutError } = mongoose.mongo
    const writeConcern = (code: number, codeName: string) =>
      new MongoWriteConcernError({ ok: 1, n: 1, writeConcernError: { code, codeName, errmsg: 'driver text' } } as never)
    const timeouts: Array<[string, () => Error]> = [
      ['MaxTimeMSExpired (50)', () => new MongoServerError({ ok: 0, code: 50, codeName: 'MaxTimeMSExpired', errmsg: 'driver text' })],
      ['a write concern error 50 (maxTimeMS ran out waiting for the majority)', () => writeConcern(50, 'MaxTimeMSExpired')],
      ['a write concern error 64 (WriteConcernTimeout)', () => writeConcern(64, 'WriteConcernTimeout')],
      ['MongoOperationTimeoutError (timeoutMS, no code)', () => new MongoOperationTimeoutError('Timed out during socket read (1000ms)')],
    ]
    for (const [what, make] of timeouts) {
      it(`maps ${what} to a 504 GatewayTimeoutError with the driver error as cause and a fixed message`, () => {
        const driverError = make()
        const e = mapMongoError(driverError) as GatewayTimeoutError
        expect(e).to.be.instanceOf(GatewayTimeoutError)
        expect(e.statusCode).to.equal(504)
        expect(e.message).to.equal('Database timed out')
        expect((e as { cause?: unknown }).cause).to.equal(driverError)
        expect(isRetryableStoreError(e), 'a queue consumer redelivers it').to.equal(true)
      })
    }

    it('leaves other server codes, and a code 50 that is not a number, unchanged', () => {
      for (const e of [
        new MongoServerError({ ok: 0, code: 2, codeName: 'BadValue', errmsg: 'x' }),
        writeConcern(100, 'UnsatisfiableWriteConcern'),
        { code: '50' },
      ]) {
        expect(mapMongoError(e)).to.equal(e)
      }
    })
  })

  describe('MongoUnitOfWork without a replica set', () => {
    it('runs the callback directly, with no session', async () => {
      const out = await new MongoUnitOfWork(false).run(async (tx) => (sessionOf(tx) === undefined ? 'no-session' : 'session'))
      expect(out).to.equal('no-session')
    })
    it('maps a duplicate key thrown by the callback', async () => {
      let caught: unknown
      try {
        await new MongoUnitOfWork(false).run(async () => {
          throw Object.assign(new Error('E11000 duplicate key'), { code: 11000, keyPattern: { email: 1 } })
        })
      } catch (e) {
        caught = e
      }
      expect(caught).to.be.instanceOf(UniqueConstraintError)
    })
  })
})
