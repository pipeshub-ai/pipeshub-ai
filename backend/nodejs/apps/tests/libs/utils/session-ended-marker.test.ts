import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import {
  ORG_REMOVED,
  MEMBERSHIP_ENDED,
  SESSION_ENDED_PREFIX,
  markMembershipsEnded,
  markOrgSessionsEnded,
  markSessionEndingActivities,
  markSessionsEnded,
  markerTime,
  orgSessionEndedKey,
  sessionEndedKey,
  setSessionEndedReader,
  setSessionEndedWriter,
  setSessionEndedRemover,
  clearStrandedSessionEnds,
  setHeldRecordGuard,
  retryStrandedSessionEnds,
  strandedCount,
  unsettledCount,
  unsweptCount,
  sweepErasedOrgRecords,
  setSessionEndedLister,
} from '../../../src/libs/utils/session-ended-marker'
import { setSessionClockSource } from '../../../src/libs/utils/session-clock'
import { Logger } from '../../../src/libs/services/logger.service'
import { setsRemoved } from '../../../src/libs/utils/session-end-hooks'
import { UserActivities } from '../../../src/modules/auth/schema/userActivities.schema'
import { Users } from '../../../src/modules/user_management/schema/users.schema'
import { Org } from '../../../src/modules/user_management/schema/org.schema'
import { SESSION_INVALIDATING_ACTIVITIES, userActivitiesType } from '../../../src/libs/utils/userActivities.utils'

// The Python services read, from the shared store, the latest time an account's session ended (and an organisation's).
// Every store that writes the thing that ends a session records it there, whichever code path wrote it, and an earlier
// time never replaces a later one.

const ORG = new mongoose.Types.ObjectId()
const USER = new mongoose.Types.ObjectId()
const at = new Date('2026-11-26T10:00:00.123Z')

describe('the session end the Python services read', () => {
  let store: Map<string, string>
  let writes: Array<[string, { at: number; type: string }]>

  beforeEach(() => {
    store = new Map()
    writes = []
    setSessionEndedReader(async (key) => store.get(key) ?? null)
    setSessionEndedWriter(async (key, value) => {
      store.set(key, value)
      writes.push([key, JSON.parse(value)])
    })
  })

  afterEach(() => {
    setSessionEndedWriter()
    setSessionEndedReader()
    clearStrandedSessionEnds()
    sinon.restore()
  })

  it('at start-up, removes the records of erased organisations only, and goes on past one it cannot ask about', async () => {
    const erased = new mongoose.Types.ObjectId()
    const unknown = new mongoose.Types.ObjectId()
    const kept = [`${SESSION_ENDED_PREFIX}${ORG}/${USER}`, `${SESSION_ENDED_PREFIX}${unknown}/${USER}`, `${SESSION_ENDED_PREFIX}_replay`]
    const gone = [`${SESSION_ENDED_PREFIX}${erased}/${USER}`, `${SESSION_ENDED_PREFIX}${erased}/_org`]
    for (const key of [...kept, ...gone]) store.set(key, '{"at":1,"type":"LOGOUT"}')
    setSessionEndedLister(async (dir) => [...store.keys()].filter((k) => k.startsWith(dir)))
    setSessionEndedRemover(async (key) => {
      store.delete(key)
    })
    sinon.stub(Logger.prototype, 'warn')
    const asked: string[] = []
    try {
      const removed = await sweepErasedOrgRecords(async (orgId) => {
        asked.push(orgId)
        if (orgId === String(unknown)) throw new Error('erase record unreadable')
        return orgId === String(erased)
      })
      expect(removed).to.deep.equal({ removed: 2, failed: 1 })
      expect([...store.keys()].sort()).to.deep.equal([...kept].sort())
      expect(asked.sort()).to.deep.equal([String(ORG), String(erased), String(unknown)].sort())
    } finally {
      setSessionEndedLister()
      setSessionEndedRemover()
    }
  })

  describe('markSessionEndingActivities', () => {
    for (const type of SESSION_INVALIDATING_ACTIVITIES) {
      it(`records a ${type} for the user and org it names, with its own time`, async () => {
        await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: type, createdAt: at }])
        expect(writes).to.deep.equal([[`${SESSION_ENDED_PREFIX}${ORG}/${USER}`, { at: at.getTime(), type }]])
      })
    }

    it('ignores activities that do not end a session', async () => {
      await markSessionEndingActivities(
        [userActivitiesType.LOGIN, userActivitiesType.WRONG_PASSWORD, userActivitiesType.LOGIN_ATTEMPT, userActivitiesType.OTP_GENERATE].map(
          (activityType) => ({ orgId: ORG, userId: USER, activityType, createdAt: at }),
        ),
      )
      expect(writes).to.have.length(0)
    })

    it('skips an entry with no user or no org', async () => {
      await markSessionEndingActivities([
        { orgId: ORG, activityType: userActivitiesType.LOGOUT },
        { userId: USER, activityType: userActivitiesType.LOGOUT },
      ])
      expect(writes).to.have.length(0)
    })

    it('does not fail the write when the store cannot be written or read', async () => {
      setSessionEndedWriter(async () => {
        throw new Error('store down')
      })
      await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
      setSessionEndedReader(async () => {
        throw new Error('store down')
      })
      await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
    })
  })

  describe('a store that fails for a moment', () => {
    it('writes the record on a later try when the first write fails', async () => {
      let calls = 0
      const stored: string[] = []
      setSessionEndedReader(async () => null)
      setSessionEndedWriter(async (key) => {
        calls += 1
        if (calls === 1) throw new Error('store down')
        stored.push(key)
        return true
      })
      await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
      expect(calls).to.equal(2)
      expect(stored).to.deep.equal([`${SESSION_ENDED_PREFIX}${ORG}/${USER}`])
    })

    it('keeps a record that failed every try and writes it once the store is back', async () => {
      let up = false
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => {
        if (!up) throw new Error('store down')
        return stored.get(key) ?? null
      })
      setSessionEndedWriter(async (key, v) => {
        if (!up) throw new Error('store down')
        stored.set(key, v)
        return true
      })
      await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
      expect(stored.size).to.equal(0)
      expect(await retryStrandedSessionEnds()).to.equal(1) // still down: kept
      up = true
      expect(await retryStrandedSessionEnds()).to.equal(0)
      expect(JSON.parse(stored.get(`${SESSION_ENDED_PREFIX}${ORG}/${USER}`) as string).type).to.equal(userActivitiesType.LOGOUT)
    })

    it('counts a held record as unsettled for the whole retry, and keeps a later time held meanwhile', async () => {
      let mode: 'down' | 'gate' | 'up' = 'down'
      let release: () => void = () => undefined
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => stored.get(key) ?? null)
      setSessionEndedWriter(async (key, v, expected) => {
        if (mode === 'down') throw new Error('store down')
        if (mode === 'gate') await new Promise<void>((resolve) => { release = resolve })
        if ((stored.get(key) ?? null) !== expected) return false
        stored.set(key, v)
        return true
      })
      const key = `${SESSION_ENDED_PREFIX}${ORG}/${USER}`
      await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
      expect(strandedCount()).to.equal(1)
      mode = 'gate'
      const retry = retryStrandedSessionEnds()
      await new Promise((r) => setTimeout(r, 20))
      expect(strandedCount(), 'held while the write is under way').to.equal(1)
      expect(unsettledCount()).to.equal(1)
      expect(stored.size).to.equal(0)
      mode = 'up'
      release()
      expect(await retry).to.equal(0)
      expect(unsettledCount()).to.equal(0)
      expect(stored.has(key)).to.equal(true)
    })

    it('keeps a later time held while the earlier one is being written by a retry', async () => {
      let mode: 'down' | 'gate' | 'after' = 'down'
      let release: () => void = () => undefined
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => stored.get(key) ?? null)
      setSessionEndedWriter(async (key, v, expected) => {
        if (mode === 'down') throw new Error('store down')
        if (mode === 'gate') {
          mode = 'after' // only the retry's write waits; a later record's write fails
          await new Promise<void>((resolve) => { release = resolve })
        } else {
          throw new Error('store down')
        }
        if ((stored.get(key) ?? null) !== expected) return false
        stored.set(key, v)
        return true
      })
      const error = sinon.stub(Logger.prototype, 'error')
      try {
        const key = `${SESSION_ENDED_PREFIX}${ORG}/${USER}`
        const first = at.getTime()
        const later = first + 60_000
        await markSessionsEnded([{ orgId: String(ORG), userId: String(USER) }], first)
        expect(strandedCount()).to.equal(1)
        mode = 'gate'
        const retry = retryStrandedSessionEnds()
        await new Promise((r) => setTimeout(r, 20))
        // a newer end of the same account fails every try while the retry of the earlier one is awaited
        await markSessionsEnded([{ orgId: String(ORG), userId: String(USER) }], later)
        release()
        expect(await retry).to.equal(1)
        expect(strandedCount(), 'the later time is still held').to.equal(1)
        expect(JSON.parse(stored.get(key) as string).at).to.equal(first)
      } finally {
        error.restore()
      }
    })

    it('drops a held record whose organisation has been erased, and keeps retrying the others', async () => {
      let up = false
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => {
        if (!up) throw new Error('store down')
        return stored.get(key) ?? null
      })
      setSessionEndedWriter(async (key, v) => {
        if (!up) throw new Error('store down')
        stored.set(key, v)
        return true
      })
      const gone = new mongoose.Types.ObjectId()
      await markSessionEndingActivities([
        { orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT },
        { orgId: gone, userId: USER, activityType: userActivitiesType.LOGOUT },
      ])
      expect(strandedCount()).to.equal(2)
      up = true
      setHeldRecordGuard(async (orgId) => orgId === String(gone))
      try {
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect([...stored.keys()]).to.deep.equal([`${SESSION_ENDED_PREFIX}${ORG}/${USER}`])
      } finally {
        setHeldRecordGuard()
      }
    })

    it('removes a held record it wrote when the organisation\'s erase finished during the write', async () => {
      let up = false
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => {
        if (!up) throw new Error('store down')
        return stored.get(key) ?? null
      })
      setSessionEndedWriter(async (key, v) => {
        if (!up) throw new Error('store down')
        stored.set(key, v)
        return true
      })
      setSessionEndedRemover(async (key) => {
        stored.delete(key)
      })
      const erasing = new mongoose.Types.ObjectId()
      await markSessionEndingActivities([
        { orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT },
        { orgId: erasing, userId: USER, activityType: userActivitiesType.LOGOUT },
      ])
      up = true
      // not erased when asked before the write; erased (and swept) by the time the write has landed
      const asked = new Map<string, number>()
      setHeldRecordGuard(async (orgId) => {
        asked.set(orgId, (asked.get(orgId) ?? 0) + 1)
        return orgId === String(erasing) && asked.get(orgId)! > 1
      })
      try {
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect([...stored.keys()]).to.deep.equal([`${SESSION_ENDED_PREFIX}${ORG}/${USER}`])
      } finally {
        setHeldRecordGuard()
        setSessionEndedRemover()
      }
    })

    it('keeps a written record, and the pass going, when the check after the write fails', async () => {
      let up = false
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => {
        if (!up) throw new Error('store down')
        return stored.get(key) ?? null
      })
      setSessionEndedWriter(async (key, v) => {
        if (!up) throw new Error('store down')
        stored.set(key, v)
        return true
      })
      const removed: string[] = []
      setSessionEndedRemover(async (key) => {
        removed.push(key)
      })
      await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
      up = true
      let calls = 0
      setHeldRecordGuard(async () => {
        calls++
        if (calls > 1) throw new Error('erase record unreadable')
        return false
      })
      try {
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect([...stored.keys()]).to.deep.equal([`${SESSION_ENDED_PREFIX}${ORG}/${USER}`])
        expect(removed).to.deep.equal([])
      } finally {
        setHeldRecordGuard()
        setSessionEndedRemover()
      }
    })

    it('asks again on the next pass when the check after the write failed, and removes the record if the org is erased', async () => {
      let up = false
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => {
        if (!up) throw new Error('store down')
        return stored.get(key) ?? null
      })
      setSessionEndedWriter(async (key, v) => {
        if (!up) throw new Error('store down')
        stored.set(key, v)
        return true
      })
      setSessionEndedRemover(async (key) => {
        stored.delete(key)
      })
      const erasing = new mongoose.Types.ObjectId()
      await markSessionEndingActivities([
        { orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT },
        { orgId: erasing, userId: USER, activityType: userActivitiesType.LOGOUT },
      ])
      up = true
      // before the write: not erased; after it: the check fails; on the next pass: erased
      const asked = new Map<string, number>()
      setHeldRecordGuard(async (orgId) => {
        const n = (asked.get(orgId) ?? 0) + 1
        asked.set(orgId, n)
        if (orgId !== String(erasing)) return false
        if (n === 2) throw new Error('erase record unreadable')
        return n > 2
      })
      try {
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect(stored.has(`${SESSION_ENDED_PREFIX}${erasing}/${USER}`)).to.equal(true)
        expect(unsweptCount()).to.equal(1)
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect([...stored.keys()]).to.deep.equal([`${SESSION_ENDED_PREFIX}${ORG}/${USER}`])
        expect(unsweptCount()).to.equal(0)
      } finally {
        setHeldRecordGuard()
        setSessionEndedRemover()
      }
    })

    it('keeps trying to remove a record of an erased org when the removal fails', async () => {
      let up = false
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => {
        if (!up) throw new Error('store down')
        return stored.get(key) ?? null
      })
      setSessionEndedWriter(async (key, v) => {
        if (!up) throw new Error('store down')
        stored.set(key, v)
        return true
      })
      let removeUp = false
      setSessionEndedRemover(async (key) => {
        if (!removeUp) throw new Error('store down')
        stored.delete(key)
      })
      await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
      up = true
      let calls = 0
      // not erased before the write, erased after it
      setHeldRecordGuard(async () => ++calls > 1)
      try {
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect(unsweptCount()).to.equal(1)
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect(unsweptCount(), 'still failing: still kept').to.equal(1)
        removeUp = true
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect([...stored.keys()]).to.deep.equal([])
        expect(unsweptCount()).to.equal(0)
      } finally {
        setHeldRecordGuard()
        setSessionEndedRemover()
      }
    })

    it('checks every record of a pass even when the guard is cleared during it', async () => {
      let up = false
      const stored = new Map<string, string>()
      setSessionEndedReader(async (key) => {
        if (!up) throw new Error('store down')
        return stored.get(key) ?? null
      })
      setSessionEndedWriter(async (key, v) => {
        if (!up) throw new Error('store down')
        stored.set(key, v)
        return true
      })
      const gone = new mongoose.Types.ObjectId()
      // the live organisation's record is held first, so the erased one comes later in the same pass
      await markSessionEndingActivities([
        { orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT },
        { orgId: gone, userId: USER, activityType: userActivitiesType.LOGOUT },
      ])
      expect(strandedCount()).to.equal(2)
      up = true
      setHeldRecordGuard(async (orgId) => {
        setHeldRecordGuard() // cleared mid-pass, as a stop would
        return orgId === String(gone)
      })
      try {
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect([...stored.keys()]).to.deep.equal([`${SESSION_ENDED_PREFIX}${ORG}/${USER}`])
      } finally {
        setHeldRecordGuard()
      }
    })

    it('asks once per organisation before a pass writes, and once after, however many of its records are held', async () => {
      let up = false
      setSessionEndedReader(async () => {
        if (!up) throw new Error('store down')
        return null
      })
      setSessionEndedWriter(async () => {
        if (!up) throw new Error('store down')
        return true
      })
      const users = [1, 2, 3, 4].map(() => new mongoose.Types.ObjectId())
      await markSessionEndingActivities(
        users.map((u) => ({ orgId: ORG, userId: u, activityType: userActivitiesType.LOGOUT })),
      )
      expect(strandedCount()).to.equal(4)
      up = true
      let asked = 0
      setHeldRecordGuard(async () => {
        asked++
        return false
      })
      try {
        expect(await retryStrandedSessionEnds()).to.equal(0)
        expect(asked).to.equal(2)
      } finally {
        setHeldRecordGuard()
      }
    })

    it('keeps a held record when it cannot be learned whether its organisation was erased', async () => {
      const stored = new Map<string, string>()
      let up = false
      setSessionEndedReader(async (key) => {
        if (!up) throw new Error('store down')
        return stored.get(key) ?? null
      })
      setSessionEndedWriter(async (key, v) => {
        if (!up) throw new Error('store down')
        stored.set(key, v)
        return true
      })
      await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
      up = true
      setHeldRecordGuard(async () => {
        throw new Error('unknown')
      })
      try {
        expect(await retryStrandedSessionEnds()).to.equal(1)
        expect(stored.size).to.equal(0)
      } finally {
        setHeldRecordGuard()
      }
    })

    it('counts a write that is under way as unsettled until it has finished', async () => {
      let release: () => void = () => undefined
      setSessionEndedReader(async () => null)
      setSessionEndedWriter(async () => {
        await new Promise<void>((resolve) => { release = resolve })
        return true
      })
      const write = markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
      await new Promise((r) => setTimeout(r, 20))
      expect(strandedCount()).to.equal(0)
      expect(unsettledCount()).to.equal(1)
      release()
      await write
      expect(unsettledCount()).to.equal(0)
    })

    it('gives up after its retries and logs the error type only', async () => {
      let calls = 0
      const error = sinon.stub(Logger.prototype, 'error')
      try {
        setSessionEndedReader(async () => null)
        setSessionEndedWriter(async () => {
          calls += 1
          throw new TypeError('store down at secret-value')
        })
        await markSessionEndingActivities([{ orgId: ORG, userId: USER, activityType: userActivitiesType.LOGOUT }])
        expect(calls).to.equal(3)
        const line = error.getCalls().find((c) => c.args[0] === 'session_ended_marker.write_failed')
        expect(line?.args[1]).to.deep.equal({ error_type: 'TypeError' })
        expect(JSON.stringify(error.args)).to.not.contain('secret-value')
      } finally {
        error.restore()
      }
    })
  })

  describe('the recorded time never moves back', () => {
    it('keeps a later time when an earlier event is recorded after it', async () => {
      await markSessionsEnded([{ orgId: 'o', userId: 'u' }], 2_000, 'ROLE CHANGED')
      await markSessionsEnded([{ orgId: 'o', userId: 'u' }], 1_000, 'LOGOUT')
      expect(JSON.parse(store.get(sessionEndedKey('o', 'u')) as string)).to.deep.equal({ at: 2_000, type: 'ROLE CHANGED' })
      expect(writes).to.have.length(1)
    })

    it('moves forward to a later event, and to one at the very same time', async () => {
      await markSessionsEnded([{ orgId: 'o', userId: 'u' }], 1_000, 'LOGOUT')
      await markSessionsEnded([{ orgId: 'o', userId: 'u' }], 3_000, 'ACCOUNT BLOCKED')
      await markSessionsEnded([{ orgId: 'o', userId: 'u' }], 3_000, 'PASSWORD CHANGED')
      expect(markerTime(store.get(sessionEndedKey('o', 'u')))).to.equal(3_000)
    })

    it('reads the time from a record, its JSON text, a bare number or nothing usable', () => {
      expect(markerTime({ at: 5 })).to.equal(5)
      expect(markerTime('{"at":6,"type":"LOGOUT"}')).to.equal(6)
      expect(markerTime(7)).to.equal(7)
      for (const bad of [null, undefined, '', 'soon', '{"at":"x"}', {}, [], true]) {
        expect(markerTime(bad)).to.equal(0)
      }
    })
  })

  describe('an organisation or a membership that ended', () => {
    it('records a removed organisation under its own key', async () => {
      await markOrgSessionsEnded('o1', 4_000)
      expect(writes).to.deep.equal([[`${SESSION_ENDED_PREFIX}o1/_org`, { at: 4_000, type: ORG_REMOVED }]])
      expect(orgSessionEndedKey('o1')).to.equal(`${SESSION_ENDED_PREFIX}o1/_org`)
    })

    it('records each membership that ended for its own user and org', async () => {
      await markMembershipsEnded([{ orgId: ORG, userId: USER }, { orgId: 'o2', userId: 'u2' }], 5_000)
      expect(writes.map(([k, v]) => [k, v.type])).to.deep.equal([
        [`${SESSION_ENDED_PREFIX}${ORG}/${USER}`, MEMBERSHIP_ENDED],
        [`${SESSION_ENDED_PREFIX}o2/u2`, MEMBERSHIP_ENDED],
      ])
    })

    it('skips an empty org or user', async () => {
      await markOrgSessionsEnded('')
      await markMembershipsEnded([{ orgId: '', userId: 'u' }, { orgId: 'o', userId: undefined }])
      expect(writes).to.have.length(0)
    })

    it('tells an update that removes from one that does not', () => {
      expect(setsRemoved({ $set: { isDeleted: true } })).to.equal(true)
      expect(setsRemoved({ isDeleted: true })).to.equal(true)
      for (const other of [{ $set: { isDeleted: false } }, { $set: { fullName: 'x' } }, {}, [], null, undefined]) {
        expect(setsRemoved(other as never)).to.equal(false)
      }
    })
  })

  describe('the activity model, whichever call wrote the row', () => {
    beforeEach(() => {
      // No database: the driver call is answered, so the model's own hooks run as they do in production.
      sinon.stub(UserActivities.collection, 'insertOne').resolves({ acknowledged: true, insertedId: new mongoose.Types.ObjectId() } as never)
      sinon.stub(UserActivities.collection, 'insertMany').resolves({ acknowledged: true, insertedCount: 1, insertedIds: {} } as never)
    })

    const entry = (activityType: string) => ({ orgId: ORG, userId: USER, activityType, ipAddress: '1.1.1.1' })

    for (const type of SESSION_INVALIDATING_ACTIVITIES) {
      it(`create() of a ${type} records it`, async () => {
        await UserActivities.create(entry(type) as never);
        expect(writes.map(([, v]) => v.type)).to.deep.equal([type])
      })

      it(`insertMany() of a ${type} records it`, async () => {
        await UserActivities.insertMany([entry(type)] as never);
        expect(writes.map(([, v]) => v.type)).to.deep.equal([type])
      })
    }

    it('records nothing for an activity that does not end a session', async () => {
      await UserActivities.create(entry(userActivitiesType.LOGIN) as never);
      await UserActivities.insertMany([entry(userActivitiesType.WRONG_PASSWORD)] as never);
      expect(writes).to.have.length(0)
    })
  })

  describe('the user model, whichever call ended the membership', () => {
    const rows = [{ _id: USER, orgId: ORG }, { _id: new mongoose.Types.ObjectId(), orgId: ORG }]

    const stubFind = (found: unknown[] = rows) => {
      const lean = sinon.stub().resolves(found)
      return sinon.stub(Users, 'find').returns({ limit: () => ({ lean }), lean } as never)
    }

    it('records a user saved as removed', async () => {
      sinon.stub(Users.collection, 'insertOne').resolves({ acknowledged: true } as never)
      const user = new Users({ orgId: ORG, email: 'a@x.test', fullName: 'A', role: 'member', slug: 's' })
      user.isNew = false
      sinon.stub(Users.collection, 'updateOne').resolves({ acknowledged: true, matchedCount: 1, modifiedCount: 1 } as never)
      user.isDeleted = true
      await user.save()
      expect(writes.map(([k, v]) => [k, v.type])).to.deep.equal([[`${SESSION_ENDED_PREFIX}${ORG}/${user._id}`, MEMBERSHIP_ENDED]])
    })

    it('records every user an updateMany removes, found before the update changes who matches', async () => {
      stubFind()
      sinon.stub(Users.collection, 'updateMany').resolves({ acknowledged: true, matchedCount: 2, modifiedCount: 2 } as never)
      await Users.updateMany({ orgId: ORG, isDeleted: false }, { $set: { isDeleted: true } })
      expect(writes.map(([k]) => k).sort()).to.deep.equal(rows.map((r) => `${SESSION_ENDED_PREFIX}${ORG}/${r._id}`).sort())
    })

    it('records the user an updateOne removes', async () => {
      stubFind()
      sinon.stub(Users.collection, 'updateOne').resolves({ acknowledged: true, matchedCount: 1, modifiedCount: 1 } as never)
      await Users.updateOne({ _id: USER }, { $set: { isDeleted: true } })
      expect(writes.length).to.be.greaterThan(0)
      expect(writes[0]![1].type).to.equal(MEMBERSHIP_ENDED)
    })

    it('records a user a directory or SCIM sync removes with a bare update document (no $set)', async () => {
      stubFind()
      sinon.stub(Users.collection, 'updateOne').resolves({ acknowledged: true, matchedCount: 1, modifiedCount: 1 } as never)
      await Users.updateOne({ _id: USER, orgId: ORG }, { isDeleted: true, deprovisionedBy: 'scim', status: 'REMOVED' } as never)
      expect(writes.map(([, v]) => v.type)).to.include(MEMBERSHIP_ENDED)
    })

    it('records a user that findOneAndUpdate removes', async () => {
      stubFind()
      sinon.stub(Users.collection, 'findOneAndUpdate').resolves(rows[0] as never)
      await Users.findOneAndUpdate({ _id: USER, orgId: ORG }, { $set: { isDeleted: true, hasLoggedIn: false } }).catch(() => undefined)
      expect(writes.map(([, v]) => v.type)).to.include(MEMBERSHIP_ENDED)
    })

    it('looks up who an update removes in the update\'s own session and order', async () => {
      const find = stubFind()
      sinon.stub(Users.collection, 'updateOne').resolves({ acknowledged: true, matchedCount: 1, modifiedCount: 1 } as never)
      const session = { id: 'the-write-session' }
      await Users.updateOne({ orgId: ORG }, { $set: { isDeleted: true } }, { session, sort: { createdAt: -1 } } as never)
        .catch(() => undefined)
      expect(find.calledOnce).to.equal(true)
      const options = find.firstCall.args[2] as { session?: unknown; sort?: unknown }
      expect(options.session).to.deep.equal(session)
      expect(options.sort).to.deep.equal({ createdAt: -1 })
    })

    it('records the row findOneAndUpdate wrote, not another the earlier lookup found', async () => {
      stubFind([rows[1]])
      sinon.stub(Users.collection, 'findOneAndUpdate').resolves(rows[0] as never)
      await Users.findOneAndUpdate({ orgId: ORG }, { $set: { isDeleted: true } }, { sort: { createdAt: 1 } })
      expect(writes.map(([k]) => k)).to.deep.equal([`${SESSION_ENDED_PREFIX}${ORG}/${USER}`])
    })

    it('records nothing when findOneAndUpdate matched no one', async () => {
      stubFind()
      sinon.stub(Users.collection, 'findOneAndUpdate').resolves(null as never)
      await Users.findOneAndUpdate({ _id: USER, orgId: ORG }, { $set: { isDeleted: true } })
      expect(writes).to.have.length(0)
    })

    it('records nothing for an update that does not remove anyone', async () => {
      const find = sinon.stub(Users, 'find')
      sinon.stub(Users.collection, 'updateMany').resolves({ acknowledged: true, matchedCount: 2, modifiedCount: 2 } as never)
      await Users.updateMany({ orgId: ORG }, { $set: { fullName: 'x' } })
      expect(writes).to.have.length(0)
      expect(find.called).to.equal(false)
    })
  })

  describe('the organisation model, whichever call removed it', () => {
    it('records an organisation updated as removed, under its own key', async () => {
      const lean = sinon.stub().resolves([{ _id: ORG }])
      sinon.stub(Org, 'find').returns({ lean } as never)
      sinon.stub(Org.collection, 'updateOne').resolves({ acknowledged: true, matchedCount: 1, modifiedCount: 1 } as never)
      await Org.updateOne({ _id: ORG }, { $set: { isDeleted: true } })
      expect(writes.map(([k, v]) => [k, v.type])).to.deep.equal([[`${SESSION_ENDED_PREFIX}${ORG}/_org`, ORG_REMOVED]])
    })

    it('records nothing for an update that leaves the organisation in place', async () => {
      sinon.stub(Org.collection, 'updateOne').resolves({ acknowledged: true, matchedCount: 1, modifiedCount: 1 } as never)
      await Org.updateOne({ _id: ORG }, { $set: { shortName: 'x' } })
      expect(writes).to.have.length(0)
    })
  })
})

// Several writers record ends for the same account at once (a sign-out on one instance, a role change on another).
// The stored time must be the latest of them whatever the order the writes reach the store in.
describe('the session end under writers racing', () => {
  afterEach(() => {
    setSessionEndedWriter()
    setSessionEndedReader()
  })

  /** A store with a real compare-and-set, whose reads and writes each take a turn of the event loop. */
  function racingStore() {
    const store = new Map<string, string>()
    const turn = () => new Promise<void>((r) => setImmediate(r))
    setSessionEndedReader(async (key) => {
      const v = store.get(key) ?? null
      await turn()
      return v
    })
    setSessionEndedWriter(async (key, value, expected) => {
      await turn()
      if ((store.get(key) ?? null) !== expected) return false
      store.set(key, value)
      return true
    })
    return store
  }

  const acct = [{ orgId: 'o1', userId: 'u1' }]
  const key = `${SESSION_ENDED_PREFIX}o1/u1`

  it('keeps the latest time when a later and an earlier event are recorded at the same moment', async () => {
    const store = racingStore()
    await Promise.all([
      markSessionsEnded(acct, 3000, 'LOGOUT'),
      markSessionsEnded(acct, 2000, 'ROLE CHANGED'),
    ])
    expect(markerTime(store.get(key))).to.equal(3000)
  })

  it('keeps the latest of many events recorded together, in any order', async () => {
    for (let round = 0; round < 20; round++) {
      const store = racingStore()
      const times = [5, 1, 9, 3, 7, 2, 8, 4, 6].map((t) => t * 1000 + round)
      await Promise.all(times.map((t) => markSessionsEnded(acct, t, 'ROLE CHANGED')))
      expect(markerTime(store.get(key)), `round ${round}`).to.equal(Math.max(...times))
    }
  })

  it('writes with the value it read as the condition, so a write that lost the race is retried, not applied', async () => {
    const store = racingStore()
    store.set(key, JSON.stringify({ at: 1000, type: 'LOGOUT' }))
    const seen: Array<string | null> = []
    setSessionEndedWriter(async (k, value, expected) => {
      seen.push(expected)
      if (seen.length === 1) {
        store.set(k, JSON.stringify({ at: 4000, type: 'LOGOUT' })) // another writer got in between the read and this write
        return false
      }
      if ((store.get(k) ?? null) !== expected) return false
      store.set(k, value)
      return true
    })
    await markSessionsEnded(acct, 2000, 'ROLE CHANGED')
    expect(markerTime(store.get(key)), 'the later time stands').to.equal(4000)
    expect(seen[0]).to.equal(JSON.stringify({ at: 1000, type: 'LOGOUT' }))
  })

  it('a writer that answers nothing is taken to have written', async () => {
    const written: string[] = []
    setSessionEndedReader(async () => null)
    setSessionEndedWriter(async (_k, value) => {
      written.push(value)
    })
    await markSessionsEnded(acct, 1500, 'LOGOUT')
    expect(written).to.have.length(1)
  })
})


// A session-ending activity is timed by the shared session clock, not this instance's: the start of a session was stamped by
// whichever instance signed the person in, and the two have to be comparable.
describe('the time the activity model gives a session-ending activity', () => {
  let insertOne: sinon.SinonStub
  const AHEAD = 5_000

  beforeEach(() => {
    // This process's clock is the store's plus `AHEAD`: a row stamped from this process's own clock would be that much late.
    setSessionClockSource(async () => Date.now() + AHEAD)
    setSessionEndedReader(async () => null)
    setSessionEndedWriter(async () => true)
    insertOne = sinon.stub(UserActivities.collection, 'insertOne').resolves({ acknowledged: true, insertedId: new mongoose.Types.ObjectId() } as never)
  })
  afterEach(() => {
    sinon.restore()
    setSessionClockSource(async () => Date.now())
    setSessionEndedReader()
    setSessionEndedWriter()
  })

  const entry = (activityType: string) => ({ orgId: ORG, userId: USER, activityType, ipAddress: '1.1.1.1' })
  const stamped = () => (insertOne.firstCall.args[0] as { createdAt: Date }).createdAt.getTime()

  for (const type of SESSION_INVALIDATING_ACTIVITIES) {
    it(`a ${type} is stamped from the shared clock, not this process's`, async () => {
      const before = Date.now()
      await UserActivities.create(entry(type) as never)
      expect(stamped() - before, `stamped ${stamped() - before} ms from now`).to.be.within(AHEAD - 50, AHEAD + 1000)
    })
  }

  it('an activity that does not end a session keeps the model\'s own time', async () => {
    const before = Date.now()
    await UserActivities.create(entry(userActivitiesType.LOGIN) as never)
    expect(stamped() - before).to.be.within(-50, 1000)
  })

  it('a time the writer gave the row is kept', async () => {
    const given = new Date(Date.now() - 60_000)
    await UserActivities.create({ ...entry(userActivitiesType.LOGOUT), createdAt: given } as never)
    expect(stamped()).to.equal(given.getTime())
  })
})
