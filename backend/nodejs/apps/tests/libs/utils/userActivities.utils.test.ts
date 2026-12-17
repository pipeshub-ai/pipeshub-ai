import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { activityEndsSession, hasSessionStart, SESSION_INVALIDATING_ACTIVITIES, userActivitiesType } from '../../../src/libs/utils/userActivities.utils'

describe('userActivities.utils', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('userActivitiesType', () => {
    it('should have LOGIN activity type', () => {
      expect(userActivitiesType.LOGIN).to.equal('LOGIN')
    })

    it('should have LOGOUT activity type', () => {
      expect(userActivitiesType.LOGOUT).to.equal('LOGOUT')
    })

    it('should have OTP_GENERATE activity type', () => {
      expect(userActivitiesType.OTP_GENERATE).to.equal('OTP GENERATE')
    })

    it('should have LOGIN_ATTEMPT activity type', () => {
      expect(userActivitiesType.LOGIN_ATTEMPT).to.equal('LOGIN ATTEMPT')
    })

    it('should have WRONG_PASSWORD activity type', () => {
      expect(userActivitiesType.WRONG_PASSWORD).to.equal('WRONG PASSWORD')
    })

    it('should have WRONG_OTP activity type', () => {
      expect(userActivitiesType.WRONG_OTP).to.equal('WRONG OTP')
    })

    it('should have REFRESH_TOKEN activity type', () => {
      expect(userActivitiesType.REFRESH_TOKEN).to.equal('REFRESH TOKEN')
    })

    it('should have PASSWORD_CHANGED activity type', () => {
      expect(userActivitiesType.PASSWORD_CHANGED).to.equal('PASSWORD CHANGED')
    })

    it('should have ROLE_CHANGED activity type', () => {
      expect(userActivitiesType.ROLE_CHANGED).to.equal('ROLE CHANGED')
    })

    it('should have ACCOUNT_BLOCKED activity type', () => {
      expect(userActivitiesType.ACCOUNT_BLOCKED).to.equal('ACCOUNT BLOCKED')
    })

    it('should have ACCOUNT_DELETED activity type', () => {
      expect(userActivitiesType.ACCOUNT_DELETED).to.equal('ACCOUNT DELETED')
    })

    it('should have exactly 14 activity types', () => {
      expect(Object.keys(userActivitiesType)).to.have.length(14)
    })

    it('should have unique values for all activity types', () => {
      const values = Object.values(userActivitiesType)
      const uniqueValues = new Set(values)
      expect(uniqueValues.size).to.equal(values.length)
    })
  })

  describe('SESSION_INVALIDATING_ACTIVITIES', () => {
    it('lists every activity that must end a session', () => {
      expect([...SESSION_INVALIDATING_ACTIVITIES]).to.have.members([
        userActivitiesType.LOGOUT,
        userActivitiesType.PASSWORD_CHANGED,
        userActivitiesType.ROLE_CHANGED,
        userActivitiesType.ACCOUNT_BLOCKED,
        userActivitiesType.ACCOUNT_DELETED,
        userActivitiesType.ACCOUNT_RESTORED,
        userActivitiesType.ACCOUNT_DISABLED,
      ])
    })

    it('leaves activities that must not end a session out', () => {
      const kept = [
        userActivitiesType.LOGIN,
        userActivitiesType.LOGIN_ATTEMPT,
        userActivitiesType.OTP_GENERATE,
        userActivitiesType.REFRESH_TOKEN,
        userActivitiesType.WRONG_OTP,
        userActivitiesType.WRONG_PASSWORD,
        userActivitiesType.ACCOUNT_ENABLED,
      ]
      const invalidating: readonly string[] = SESSION_INVALIDATING_ACTIVITIES
      kept.forEach((activity) => {
        expect(invalidating).to.not.include(activity)
      })
    })
  })

  describe('activityEndsSession', () => {
    const start = 1_700_000_000_123
    const at = (ms: number) => new Date(start + ms)

    it('ends a session when any ending event is at or after its start', () => {
      for (const activityType of [...SESSION_INVALIDATING_ACTIVITIES]) {
        expect(activityEndsSession({ activityType, createdAt: at(0) }, start)).to.equal(true)
        expect(activityEndsSession({ activityType, createdAt: at(1) }, start)).to.equal(true)
        expect(activityEndsSession({ activityType, createdAt: at(86_400_000) }, start)).to.equal(true)
      }
    })

    it('gives no allowance to any type of event: one a millisecond after the start ends it', () => {
      for (const activityType of ['LOGOUT', 'PASSWORD CHANGED', 'ROLE CHANGED', 'ACCOUNT BLOCKED', 'ACCOUNT DELETED', 'ACCOUNT RESTORED']) {
        expect(activityEndsSession({ activityType, createdAt: at(1) }, start), activityType).to.equal(true)
      }
    })

    it('leaves a session that began after the event alone', () => {
      for (const activityType of [...SESSION_INVALIDATING_ACTIVITIES]) {
        expect(activityEndsSession({ activityType, createdAt: at(-1) }, start)).to.equal(false)
        expect(activityEndsSession({ activityType, createdAt: at(-60_000) }, start)).to.equal(false)
      }
    })

    it('treats a session with no recorded start, or an unusable one, as ended', () => {
      const activity = { activityType: 'LOGOUT', createdAt: at(-60_000) }
      expect(activityEndsSession(activity, undefined)).to.equal(true)
      expect(activityEndsSession(activity, Number.NaN)).to.equal(true)
      expect(activityEndsSession(activity, 'x' as never)).to.equal(true)
    })

    it('reads a missing event time as the oldest possible', () => {
      expect(activityEndsSession({ activityType: 'LOGOUT' }, start)).to.equal(false)
    })

    it('names a session start only for a finite number', () => {
      expect(hasSessionStart(start)).to.equal(true)
      for (const bad of [undefined, null, 'x', Number.NaN, Number.POSITIVE_INFINITY, {}]) {
        expect(hasSessionStart(bad)).to.equal(false)
      }
    })

    it('does not count a reactivation as ending a session', () => {
      expect(SESSION_INVALIDATING_ACTIVITIES).to.not.include('ACCOUNT ENABLED')
    })

    it('counts a restore as session-ending', () => {
      expect(SESSION_INVALIDATING_ACTIVITIES).to.include('ACCOUNT RESTORED')
    })
  })
})
