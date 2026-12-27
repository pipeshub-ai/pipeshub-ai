import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import {
  afterCommit,
  abortAndDiscard,
  commitAndFollowUp,
  discardAfterCommit,
  runAfterCommit,
} from '../../../src/libs/utils/transaction-follow-up'
import { inMongoTransaction } from '../../../src/libs/repositories/agent-harness/durable-transaction/mongo'
import { MongoUnitOfWork } from '../../../src/libs/repositories/mongo'
import { Logger } from '../../../src/libs/services/logger.service'

// What a write records outside the database (the session end the Python services read) must describe only what was kept:
// inside a transaction it waits for the commit, and a rolled-back transaction, or an attempt that is run again, leaves nothing.

const inTx = () => ({ inTransaction: () => true })

describe('follow-up work after a transaction commits', () => {
  afterEach(() => sinon.restore())

  it('runs at once when there is no transaction', async () => {
    const ran: string[] = []
    await afterCommit(undefined, async () => void ran.push('a'))
    await afterCommit({ inTransaction: () => false }, async () => void ran.push('b'))
    expect(ran).to.deep.equal(['a', 'b'])
  })

  it('waits for the commit inside a transaction, then runs once, in order', async () => {
    const s = inTx()
    const ran: string[] = []
    await afterCommit(s, async () => void ran.push('a'))
    await afterCommit(s, async () => void ran.push('b'))
    expect(ran).to.deep.equal([])
    await runAfterCommit(s)
    await runAfterCommit(s)
    expect(ran).to.deep.equal(['a', 'b'])
  })

  it('drops what an attempt registered when the transaction is run again', async () => {
    const s = inTx()
    const ran: string[] = []
    await afterCommit(s, async () => void ran.push('first attempt'))
    discardAfterCommit(s)
    await afterCommit(s, async () => void ran.push('second attempt'))
    await runAfterCommit(s)
    expect(ran).to.deep.equal(['second attempt'])
  })

  it('a failing follow-up is logged by its type only and does not stop the next', async () => {
    const s = inTx()
    const ran: string[] = []
    const warn = sinon.stub(Logger.prototype, 'warn')
    try {
      await afterCommit(s, async () => { throw new TypeError('store down at key secret-value') })
      await afterCommit(s, async () => void ran.push('next'))
      await runAfterCommit(s)
      expect(ran).to.deep.equal(['next'])
      expect(warn.calledOnce).to.equal(true)
      expect(warn.firstCall.args[0]).to.equal('after_commit.failed')
      expect(warn.firstCall.args[1]).to.deep.equal({ error_type: 'TypeError' })
      expect(JSON.stringify(warn.firstCall.args)).to.not.contain('secret-value')
    } finally {
      warn.restore()
    }
  })

  describe('the durable transaction', () => {
    /** Runs its body `attempts` times, as the driver does on a transient error; `commits` false: the last one fails. */
    const starts = (attempts: number, commits = true) => {
      const log: string[] = []
      sinon.stub(mongoose, 'startSession').resolves({
        inTransaction: () => true,
        withTransaction: async (body: () => Promise<void>) => {
          for (let i = 0; i < attempts; i++) await body()
          if (!commits) throw new Error('not committed')
          log.push('commit')
        },
        endSession: async () => void log.push('end'),
      } as never)
      return log
    }

    it('runs what the committed attempt registered, once, after the commit', async () => {
      const log = starts(2)
      let attempt = 0
      const out = await inMongoTransaction(async (session) => {
        const n = ++attempt
        await afterCommit(session, async () => void log.push(`follow-up ${n}`))
        return n
      })
      expect(out).to.equal(2)
      expect(log).to.deep.equal(['commit', 'follow-up 2', 'end'])
    })

    it('runs nothing when it did not commit', async () => {
      const log = starts(1, false)
      const failed = await inMongoTransaction(async (session) => {
        await afterCommit(session, async () => void log.push('follow-up'))
      }).catch((error: Error) => error.message)
      expect(failed).to.equal('not committed')
      expect(log).to.deep.equal(['end'])
    })
  })

  describe('a transaction the caller opens itself', () => {
    const session = () => {
      const calls: string[] = []
      return {
        calls,
        inTransaction: () => true,
        commitTransaction: async () => void calls.push('commit'),
        abortTransaction: async () => void calls.push('abort'),
      }
    }

    it('runs what its writes registered once it has committed, after the commit', async () => {
      const s = session()
      await afterCommit(s, async () => void s.calls.push('marker'))
      await commitAndFollowUp(s)
      expect(s.calls).to.deep.equal(['commit', 'marker'])
    })

    it('runs nothing when it aborts', async () => {
      const s = session()
      await afterCommit(s, async () => void s.calls.push('marker'))
      await abortAndDiscard(s)
      await runAfterCommit(s)
      expect(s.calls).to.deep.equal(['abort'])
    })

    it('runs nothing when the commit fails', async () => {
      const s = session()
      s.commitTransaction = async () => { throw new Error('commit failed') }
      await afterCommit(s, async () => void s.calls.push('marker'))
      let error: unknown
      try { await commitAndFollowUp(s) } catch (e) { error = e }
      expect((error as Error).message).to.equal('commit failed')
      expect(s.calls).to.deep.equal([])
    })
  })

  describe('through the document store unit of work', () => {
    function stubSession(commits: boolean, attempts = 1) {
      const session = {
        inTransaction: () => true,
        endSession: async () => undefined,
        withTransaction: async (body: () => Promise<unknown>) => {
          let out: unknown
          for (let i = 0; i < attempts; i++) out = await body()
          if (!commits) throw new Error('rolled back')
          return out
        },
      }
      sinon.stub(mongoose, 'startSession').resolves(session as never)
      return session
    }

    it('writes nothing when the transaction rolls back', async () => {
      const session = stubSession(false)
      const ran: string[] = []
      let error: unknown
      try {
        await new MongoUnitOfWork(true).run(async () => {
          await afterCommit(session, async () => void ran.push('marker'))
        })
      } catch (e) {
        error = e
      }
      expect(error).to.be.instanceOf(Error)
      expect(ran).to.deep.equal([])
    })

    it('writes once after the commit, and only for the attempt that committed', async () => {
      const session = stubSession(true, 2)
      const ran: string[] = []
      let attempt = 0
      await new MongoUnitOfWork(true).run(async () => {
        attempt += 1
        const registeredBy = attempt
        await afterCommit(session, async () => void ran.push(`marker of attempt ${registeredBy}`))
      })
      expect(ran).to.deep.equal(['marker of attempt 2'])
    })
  })
})
