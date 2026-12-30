import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { getCurrentOrgId } from '../../../src/libs/context/orgContext'
import { setActivityRepository } from '../../../src/libs/repositories/activity'
import { setOrgRepository } from '../../../src/libs/repositories/org'
import { setUserRepository } from '../../../src/libs/repositories/user'
import { SESSION_INVALIDATING_ACTIVITIES } from '../../../src/libs/utils/userActivities.utils'
import {
  findSessionRefusal,
  findSessionRefusals,
} from '../../../src/libs/utils/user-session.utils'
import {
  forgetOrgLiveness,
  isOrgLive,
  ORG_LIVENESS_TTL_MS,
  setOrgLivenessReader,
} from '../../../src/libs/utils/org-liveness'
import { Org } from '../../../src/modules/user_management/schema/org.schema'
import { createMockQuery } from '../../helpers/mock-mongo'

const USER_A = '64b000000000000000000001'
const USER_B = '64b000000000000000000002'
const ORG = '64b0000000000000000000aa'
const ORG_B = '64b0000000000000000000bb'
const START = 1_700_000_000_000
const logger = { error: sinon.stub() } as any

type Activity = { activityType: string; createdAt: Date; userId?: string; orgId?: string } | null

/** The stores a session check reads, as fakes: who exists, what ended their sessions, which organisations are live. */
function stores(opts: { users?: Record<string, any>; latest?: Activity; orgActive?: boolean; activityFails?: boolean } = {}) {
  const users = opts.users ?? { [USER_A]: { _id: USER_A } }
  setUserRepository({
    getLiveById: async (id: string) => users[id] ?? null,
    listLiveFieldsByIds: async (ids: string[]) => ids.flatMap((id) => (users[id] ? [users[id]] : [])),
  } as never)
  setActivityRepository({
    latestSessionEnding: async () => {
      if (opts.activityFails) throw new Error('store down')
      return opts.latest ?? null
    },
    listSessionEndingSince: async () => (opts.latest ? [{ userId: USER_A, orgId: ORG, ...opts.latest }] : []),
  } as never)
  setOrgRepository({ isActive: async () => opts.orgActive ?? true } as never)
}

const claims = (extra: Record<string, unknown> = {}) => ({ userId: USER_A, orgId: ORG, role: 'member', sst: START, ...extra })
const ended = (activityType: string, ms: number): Activity => ({ activityType, createdAt: new Date(START + ms) })

describe('user-session.utils', () => {
  afterEach(() => {
    sinon.restore()
    setUserRepository()
    setActivityRepository()
    setOrgRepository()
  })

  describe('findSessionRefusal', () => {
    it('refuses a token without a role before reading anything', async () => {
      const read = sinon.stub()
      setUserRepository({ getLiveById: read } as never)
      expect(await findSessionRefusal({ userId: USER_A, orgId: ORG, sst: START }, logger)).to.equal('Session expired, please login again')
      expect(read.called).to.equal(false)
    })

    // Every session is minted for an account of an org: one naming none is not read as any org's.
    it('refuses a session that names no org, before reading anything', async () => {
      const read = sinon.stub()
      setUserRepository({ getLiveById: read } as never)
      for (const orgId of [undefined, '']) {
        expect(await findSessionRefusal(claims({ orgId }), logger)).to.equal('Session expired, please login again')
      }
      expect(read.called).to.equal(false)
    })

    it('refuses a removed user', async () => {
      stores({ users: {} })
      expect(await findSessionRefusal(claims(), logger)).to.equal('User not found, please login again')
    })

    it('refuses every session of a removed organisation at once', async () => {
      stores({ orgActive: false })
      expect(await findSessionRefusal(claims(), logger)).to.equal('Organization not found or has been removed')
    })

    it('accepts an active user with nothing that ended the session', async () => {
      stores()
      expect(await findSessionRefusal(claims(), logger)).to.equal(null)
    })

    it('refuses a token that does not say when its session began, with or without any event', async () => {
      stores()
      expect(await findSessionRefusal(claims({ sst: undefined }), logger)).to.equal('Session expired, please login again')
      expect(await findSessionRefusal(claims({ sst: 'x' }), logger)).to.equal('Session expired, please login again')
    })

    for (const type of SESSION_INVALIDATING_ACTIVITIES) {
      it(`refuses a session that began before a ${type}, a millisecond after or a day after`, async () => {
        for (const after of [0, 1, 86_400_000]) {
          stores({ latest: ended(type, after) })
          expect(await findSessionRefusal(claims(), logger), `${after} ms`).to.equal('Session expired, please login again')
        }
      })

      it(`leaves a session that began after a ${type} alone`, async () => {
        stores({ latest: ended(type, -1) })
        expect(await findSessionRefusal(claims(), logger)).to.equal(null)
      })
    }

    it('is not undone by an event that comes after the sign-out: the newest one is still later than the session start', async () => {
      // The store answers the newest session-ending event of any type; a later role change or lock cannot move it before the start.
      stores({ latest: ended('ROLE CHANGED', 40) })
      expect(await findSessionRefusal(claims(), logger)).to.equal('Session expired, please login again')
      stores({ latest: ended('ACCOUNT BLOCKED', 40) })
      expect(await findSessionRefusal(claims(), logger)).to.equal('Session expired, please login again')
    })

    it('does not accept a session when the activity store cannot be read', async () => {
      stores({ activityFails: true })
      let error: unknown
      try {
        await findSessionRefusal(claims(), logger)
      } catch (e) {
        error = e
      }
      expect((error as Error)?.message).to.equal('store down')
    })

    it('asks for the activities of this user in this organisation only, as that organisation', async () => {
      const seen: Array<[string, string, string | undefined]> = []
      setUserRepository({ getLiveById: async () => ({ _id: USER_A }) } as never)
      setActivityRepository({
        latestSessionEnding: async (u: string, o: string) => (seen.push([u, o, getCurrentOrgId()]), null),
      } as never)
      setOrgRepository({ isActive: async () => true } as never)
      await findSessionRefusal(claims(), logger)
      expect(seen).to.deep.equal([[USER_A, ORG, ORG]])
    })
  })

  describe('the organisation liveness cache', () => {
    const live = (deleted: string[]) => {
      const asked: string[] = []
      setOrgLivenessReader(async (orgId) => {
        asked.push(orgId)
        return !deleted.includes(orgId)
      })
      return asked
    }

    it('reads each organisation once per window, and again at once after a delete here', async () => {
      const asked = live([])
      expect(await isOrgLive(ORG, 0)).to.equal(true)
      expect(await isOrgLive(ORG, ORG_LIVENESS_TTL_MS - 1)).to.equal(true)
      expect(asked).to.deep.equal([ORG])
      expect(await isOrgLive(ORG, ORG_LIVENESS_TTL_MS)).to.equal(true)
      expect(asked).to.have.length(2)
      forgetOrgLiveness(ORG)
      await isOrgLive(ORG, ORG_LIVENESS_TTL_MS + 1)
      expect(asked).to.have.length(3)
    })

    it('by default reads the organisation record: a removed one is not live', async () => {
      setOrgLivenessReader()
      const findOne = sinon.stub(Org, 'findOne').returns(createMockQuery(null))
      expect(await isOrgLive(ORG)).to.equal(false)
      expect(findOne.firstCall.args[0]).to.deep.include({ isDeleted: { $ne: true } })
    })
  })

  describe('findSessionRefusals', () => {
    it('returns [] without reading when there are no sessions', async () => {
      const read = sinon.stub()
      setUserRepository({ listLiveFieldsByIds: read } as never)
      expect(await findSessionRefusals([])).to.deep.equal([])
      expect(read.called).to.equal(false)
    })

    it('refuses a session that names no org without reading it, and still reads the others', async () => {
      stores()
      const read = sinon.spy(async (ids: string[]) => ids.map((id) => ({ _id: id })))
      setUserRepository({ listLiveFieldsByIds: read } as never)
      expect(
        await findSessionRefusals([
          { userId: USER_A, orgId: '', sst: START },
          { userId: USER_A, orgId: ORG, sst: START },
        ]),
      ).to.deep.equal(['Session expired, please login again', null])
      expect(read.calledOnce).to.equal(true)
    })

    it('refuses removed, disabled and ended sessions, in input order', async () => {
      stores({ users: { [USER_B]: { _id: USER_B, isDisabled: true }, '64b000000000000000000003': { _id: '64b000000000000000000003' } }, latest: ended('LOGOUT', 5) })
      const refusals = await findSessionRefusals([
        { userId: USER_A, orgId: ORG, sst: START },
        { userId: USER_B, orgId: ORG, sst: START },
        { userId: '64b000000000000000000003', orgId: ORG, sst: START + 10 },
      ])
      expect(refusals).to.deep.equal(['User not found, please login again', 'This account is disabled', null])
    })

    it('refuses a live session that an activity ended, and only that person\'s', async () => {
      const other = '64b000000000000000000003'
      stores({ users: { [USER_A]: { _id: USER_A }, [other]: { _id: other } }, latest: ended('LOGOUT', 5) })
      expect(
        await findSessionRefusals([
          { userId: other, orgId: ORG, sst: START },
          { userId: USER_A, orgId: ORG, sst: START },
          { userId: USER_A, orgId: ORG, sst: START + 10 },
        ]),
      ).to.deep.equal([null, 'Session expired, please login again', null])
    })

    it('refuses the sessions of a removed organisation, and sessions with no start', async () => {
      stores({ orgActive: false })
      expect(await findSessionRefusals([{ userId: USER_A, orgId: ORG, sst: START }])).to.deep.equal([
        'Organization not found or has been removed',
      ])
      stores()
      expect(await findSessionRefusals([{ userId: USER_A, orgId: ORG }])).to.deep.equal(['Session expired, please login again'])
    })

    it("reads each organisation's sessions as that organisation, in two queries per organisation", async () => {
      const seen: Array<[string, string | undefined]> = []
      setUserRepository({
        listLiveFieldsByIds: async (ids: string[]) => (seen.push(['users', getCurrentOrgId()]), ids.map((_id) => ({ _id }))),
      } as never)
      setActivityRepository({
        listSessionEndingSince: async () => (seen.push(['activities', getCurrentOrgId()]), []),
      } as never)
      setOrgRepository({ isActive: async () => true } as never)
      const refusals = await findSessionRefusals([
        { userId: USER_A, orgId: ORG, sst: START },
        { userId: USER_B, orgId: ORG_B, sst: START },
        { userId: USER_B, orgId: ORG, sst: START },
      ])
      expect(refusals).to.deep.equal([null, null, null])
      expect(seen.filter(([, o]) => o === ORG)).to.have.length(2)
      expect(seen.filter(([, o]) => o === ORG_B)).to.have.length(2)
    })

    it('reads only the events that came after the oldest session', async () => {
      let since: Date | undefined
      setUserRepository({ listLiveFieldsByIds: async (ids: string[]) => ids.map((_id) => ({ _id })) } as never)
      setActivityRepository({
        listSessionEndingSince: async (_ids: string[], s: Date) => ((since = s), []),
      } as never)
      setOrgRepository({ isActive: async () => true } as never)
      await findSessionRefusals([
        { userId: USER_A, orgId: ORG, sst: START + 60_000 },
        { userId: USER_A, orgId: ORG, sst: START },
      ])
      expect(since?.getTime()).to.equal(START)
    })
  })
})
