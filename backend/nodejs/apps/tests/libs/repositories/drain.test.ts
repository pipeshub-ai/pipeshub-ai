import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { commitWithin, mongoDrainRequested } from '../../../src/libs/repositories/mongo'

const withDb = (db: unknown) => Object.defineProperty(mongoose.connection, 'db', { value: db, configurable: true })

describe('mongoDrainRequested', () => {
  afterEach(() => { delete (mongoose.connection as any).db })

  // `draining` stops new turns so those in flight can finish; `readonly` and `retired` refuse the turn's writes, so the turn must be refused up front too
  for (const [mode, expected] of [['active', false], ['draining', true], ['readonly', true], ['retired', true], [undefined, false]] as const)
    it(`${mode ?? 'no fence document'} -> ${expected}`, async () => {
      withDb({ collection: () => ({ findOne: async () => (mode ? { _id: 'fence', mode } : null) }) })
      expect(await mongoDrainRequested()).to.equal(expected)
    })

  it('sees a fence that left active a moment ago: the very next admission is refused', async () => {
    let mode = 'active'
    withDb({ collection: () => ({ findOne: async () => ({ _id: 'fence', mode }) }) })
    expect(await mongoDrainRequested()).to.equal(false)
    mode = 'draining'
    expect(await mongoDrainRequested()).to.equal(true)
  })

  it('a read that gets no answer is aborted at 2 s, so it gives its connection back, and the turn is admitted', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      let options: { readPreference?: string; maxTimeMS?: number; signal?: AbortSignal } = {}
      // as the driver does: a read that gets no answer settles only when its signal aborts
      const findOne = (_filter: object, o: typeof options) => { options = o; return new Promise<never>((_, reject) => { o.signal?.addEventListener('abort', () => { reject(o.signal?.reason as Error) }) }) }
      withDb({ collection: () => ({ findOne }) })
      const answer = mongoDrainRequested()
      expect(options).to.include({ readPreference: 'primary', maxTimeMS: 2000 })
      clock.tick(1999)
      expect(options.signal?.aborted).to.equal(false)
      clock.tick(1)
      expect((options.signal?.reason as Error).name).to.equal('MongoOperationTimeoutError')
      expect(await answer).to.equal(false)
    } finally {
      clock.restore()
    }
  })
})

describe('commitWithin', () => {
  afterEach(() => { delete (mongoose.connection as any).db })

  it('kills the stalled session by its id document, `{ id: Binary }`, with a deadline', async () => {
    const command = sinon.stub().resolves({ ok: 1 })
    withDb({ command })
    const lsid = { id: { fake: 'binary' } }
    const session = { commitTransaction: () => new Promise<void>(() => undefined), id: lsid }
    let thrown: unknown
    await commitWithin(session as never, 5).catch((e) => { thrown = e })
    expect(thrown).to.be.instanceOf(Error)
    expect(command.firstCall.args[0]).to.deep.equal({ killSessions: [lsid], maxTimeMS: 5000 })
    // the kill is itself cancelled at its deadline: left waiting, it could abort the session id's next user
    expect(command.firstCall.args[1].signal).to.be.instanceOf(AbortSignal)
  })
})
