import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  ConnectorTypeSchema,
  CrawlingScheduleRequestSchema,
  JobStatusRequestSchema,
} from '../../../../src/modules/crawling_manager/validator/validator'

describe('crawling_manager/validator/validator', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('ConnectorTypeSchema', () => {
    it('should accept valid connector params', () => {
      const data = { params: { connector: 'drive', connectorId: 'conn-123' } }
      const result = ConnectorTypeSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject missing connector', () => {
      const data = { params: { connectorId: 'conn-123' } }
      const result = ConnectorTypeSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject missing connectorId', () => {
      const data = { params: { connector: 'drive' } }
      const result = ConnectorTypeSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })

  describe('CrawlingScheduleRequestSchema', () => {
    it('should accept valid daily schedule', () => {
      const data = {
        params: { connector: 'drive', connectorId: 'conn-123' },
        body: {
          scheduleConfig: {
            scheduleType: 'daily',
            isEnabled: true,
            timezone: 'UTC',
            hour: 10,
            minute: 30,
          },
          priority: 5,
          maxRetries: 3,
          timeout: 300000,
        },
        headers: { authorization: 'Bearer token' },
      }
      const result = CrawlingScheduleRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept valid hourly schedule', () => {
      const data = {
        params: { connector: 'drive', connectorId: 'conn-123' },
        body: {
          scheduleConfig: {
            scheduleType: 'hourly',
            isEnabled: true,
            timezone: 'UTC',
            minute: 0,
            interval: 2,
          },
          priority: 5,
          maxRetries: 3,
          timeout: 300000,
        },
        headers: { authorization: 'Bearer token' },
      }
      const result = CrawlingScheduleRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should accept valid weekly schedule', () => {
      const data = {
        params: { connector: 'drive', connectorId: 'conn-123' },
        body: {
          scheduleConfig: {
            scheduleType: 'weekly',
            isEnabled: true,
            timezone: 'UTC',
            daysOfWeek: [1, 3, 5],
            hour: 9,
            minute: 0,
          },
          priority: 5,
          maxRetries: 3,
          timeout: 300000,
        },
        headers: { authorization: 'Bearer token' },
      }
      const result = CrawlingScheduleRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject invalid priority range', () => {
      const data = {
        params: { connector: 'drive', connectorId: 'conn-123' },
        body: {
          scheduleConfig: {
            scheduleType: 'daily',
            isEnabled: true,
            timezone: 'UTC',
            hour: 10,
            minute: 30,
          },
          priority: 11,
          maxRetries: 3,
          timeout: 300000,
        },
        headers: { authorization: 'Bearer token' },
      }
      const result = CrawlingScheduleRequestSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should accept valid interval schedule', () => {
      const data = {
        params: { connector: 'confluence', connectorId: 'conn-123' },
        body: {
          scheduleConfig: {
            scheduleType: 'interval',
            isEnabled: true,
            timezone: 'UTC',
            scheduleConfig: {
              intervalMinutes: 5,
            },
          },
          priority: 5,
          maxRetries: 3,
          timeout: 300000,
        },
        headers: { authorization: 'Bearer token' },
      }
      const result = CrawlingScheduleRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject interval schedule with intervalMinutes = 0', () => {
      const data = {
        params: { connector: 'confluence', connectorId: 'conn-123' },
        body: {
          scheduleConfig: {
            scheduleType: 'interval',
            isEnabled: true,
            timezone: 'UTC',
            scheduleConfig: {
              intervalMinutes: 0,
            },
          },
          priority: 5,
          maxRetries: 3,
          timeout: 300000,
        },
        headers: { authorization: 'Bearer token' },
      }
      const result = CrawlingScheduleRequestSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject interval schedule with missing intervalMinutes', () => {
      const data = {
        params: { connector: 'confluence', connectorId: 'conn-123' },
        body: {
          scheduleConfig: {
            scheduleType: 'interval',
            isEnabled: true,
            timezone: 'UTC',
            scheduleConfig: {},
          },
          priority: 5,
          maxRetries: 3,
          timeout: 300000,
        },
        headers: { authorization: 'Bearer token' },
      }
      const result = CrawlingScheduleRequestSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject invalid cron expression', () => {
      const data = {
        params: { connector: 'drive', connectorId: 'conn-123' },
        body: {
          scheduleConfig: {
            scheduleType: 'custom',
            isEnabled: true,
            timezone: 'UTC',
            cronExpression: 'not a cron',
          },
          priority: 5,
          maxRetries: 3,
          timeout: 300000,
        },
        headers: { authorization: 'Bearer token' },
      }
      const result = CrawlingScheduleRequestSchema.safeParse(data)
      expect(result.success).to.be.false
    })

    it('should reject a cron expression long enough to exhaust memory when expanded', () => {
      const withCron = (cronExpression: string) =>
        CrawlingScheduleRequestSchema.safeParse({
          params: { connector: 'google', connectorId: 'conn-1' },
          body: {
            scheduleConfig: {
              scheduleType: 'custom',
              isEnabled: true,
              timezone: 'UTC',
              cronExpression,
            },
            priority: 5,
            maxRetries: 3,
            timeout: 300000,
          },
          headers: { authorization: 'Bearer token' },
        }).success
      expect(withCron('*,* * * * *')).to.be.true
      expect(withCron(`${Array(100).fill('*').join(',')} * * * *`)).to.be.false
    })

    describe('schedule input caps', () => {
      const parseConfig = (scheduleConfig: Record<string, unknown>) =>
        CrawlingScheduleRequestSchema.safeParse({
          params: { connector: 'drive', connectorId: 'conn-123' },
          body: { scheduleConfig, priority: 5, maxRetries: 3, timeout: 300000 },
          headers: { authorization: 'Bearer token' },
        })
      const weekly = (daysOfWeek: unknown) =>
        parseConfig({
          scheduleType: 'weekly',
          isEnabled: true,
          timezone: 'UTC',
          daysOfWeek,
          hour: 9,
          minute: 0,
        })

      it('accepts all seven days of the week', () => {
        expect(weekly([0, 1, 2, 3, 4, 5, 6]).success).to.be.true
      })

      it('accepts a single day', () => {
        expect(weekly([3]).success).to.be.true
      })

      it('rejects eight entries', () => {
        const result = weekly([0, 1, 2, 3, 4, 5, 6, 0])
        expect(result.success).to.be.false
        expect(result.error!.issues[0]!.path).to.deep.equal([
          'body',
          'scheduleConfig',
          'daysOfWeek',
        ])
      })

      it('rejects a repeated day', () => {
        const result = weekly([1, 1])
        expect(result.success).to.be.false
        expect(result.error!.issues[0]!.message).to.equal(
          'daysOfWeek must not repeat a day',
        )
      })

      it('rejects an empty list and an out-of-range day, as before', () => {
        expect(weekly([]).success).to.be.false
        expect(weekly([7]).success).to.be.false
        expect(weekly([-1]).success).to.be.false
      })

      it('rejects a body-sized daysOfWeek without reading its entries', () => {
        // A 10 MB JSON body can carry about 5M entries; 100k keeps the test fast. A getter on the first entry counts reads, so the test shows the length check stops parsing before any element is visited.
        const huge = new Array(100_000).fill(1)
        let reads = 0
        Object.defineProperty(huge, 0, {
          get: () => {
            reads += 1
            return 1
          },
        })
        const result = weekly(huge)
        expect(result.success).to.be.false
        expect(result.error!.issues).to.have.lengthOf(1)
        expect(result.error!.issues[0]!.code).to.equal('too_big')
        expect(reads).to.equal(0)
      })

      it('caps the timezone at 128 characters', () => {
        const daily = (timezone: string) =>
          parseConfig({ scheduleType: 'daily', timezone, hour: 1, minute: 0 })
        expect(daily('America/Argentina/ComodRivadavia').success).to.be.true
        expect(daily('x'.repeat(128)).success).to.be.true
        expect(daily('x'.repeat(129)).success).to.be.false
      })

      it('caps the interval schedule timezone at 128 characters', () => {
        const interval = (timezone: string) =>
          parseConfig({
            scheduleType: 'interval',
            scheduleConfig: { intervalMinutes: 30, timezone },
          })
        expect(interval('Asia/Kolkata').success).to.be.true
        expect(interval('x'.repeat(128)).success).to.be.true
        expect(interval('x'.repeat(129)).success).to.be.false
      })

      it('caps the custom schedule description at 500 characters', () => {
        const custom = (description: string) =>
          parseConfig({
            scheduleType: 'custom',
            cronExpression: '0 3 * * 1',
            description,
          })
        expect(custom('Nightly Monday crawl').success).to.be.true
        expect(custom('d'.repeat(500)).success).to.be.true
        expect(custom('d'.repeat(501)).success).to.be.false
      })
    })
  })

  describe('JobStatusRequestSchema', () => {
    it('should accept valid job status request', () => {
      const data = {
        params: { connector: 'drive', connectorId: 'conn-123' },
        headers: { authorization: 'Bearer token' },
      }
      const result = JobStatusRequestSchema.safeParse(data)
      expect(result.success).to.be.true
    })

    it('should reject missing authorization', () => {
      const data = {
        params: { connector: 'drive', connectorId: 'conn-123' },
        headers: {},
      }
      const result = JobStatusRequestSchema.safeParse(data)
      expect(result.success).to.be.false
    })
  })
})
