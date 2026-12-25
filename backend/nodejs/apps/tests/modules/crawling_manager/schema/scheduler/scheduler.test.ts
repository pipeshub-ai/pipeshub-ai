import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { CrawlingScheduleType } from '../../../../../src/modules/crawling_manager/schema/enums'

describe('crawling_manager/schema/scheduler/scheduler', () => {
  afterEach(() => {
    sinon.restore()
  })

  let mod: typeof import('../../../../../src/modules/crawling_manager/schema/scheduler/scheduler')

  before(() => {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    mod = require('../../../../../src/modules/crawling_manager/schema/scheduler/scheduler')
  })

  it('should be importable without errors', () => {
    expect(mod).to.exist
  })

  describe('specific crawling schedule interfaces', () => {
    it('should allow creating ICustomCrawlingSchedule', () => {
      const schedule: import('../../../../../src/modules/crawling_manager/schema/scheduler/scheduler').ICustomCrawlingSchedule = {
        scheduleType: CrawlingScheduleType.CUSTOM,
        scheduleConfig: { cronExpression: '0 0 * * *' },
        isEnabled: true,
        createdBy: {} as any,
        lastUpdatedBy: {} as any,
      }
      expect(schedule.scheduleType).to.equal(CrawlingScheduleType.CUSTOM)
    })

    it('should allow creating IWeeklyCrawlingSchedule', () => {
      const schedule: import('../../../../../src/modules/crawling_manager/schema/scheduler/scheduler').IWeeklyCrawlingSchedule = {
        scheduleType: CrawlingScheduleType.WEEKLY,
        scheduleConfig: { daysOfWeek: [0, 6], hour: 8, minute: 0 },
        isEnabled: true,
        createdBy: {} as any,
        lastUpdatedBy: {} as any,
      }
      expect(schedule.scheduleType).to.equal(CrawlingScheduleType.WEEKLY)
    })

    it('should allow creating IDailyCrawlingSchedule', () => {
      const schedule: import('../../../../../src/modules/crawling_manager/schema/scheduler/scheduler').IDailyCrawlingSchedule = {
        scheduleType: CrawlingScheduleType.DAILY,
        scheduleConfig: { hour: 12, minute: 30 },
        isEnabled: true,
        createdBy: {} as any,
        lastUpdatedBy: {} as any,
      }
      expect(schedule.scheduleType).to.equal(CrawlingScheduleType.DAILY)
    })

    it('should allow creating IHourlyCrawlingSchedule', () => {
      const schedule: import('../../../../../src/modules/crawling_manager/schema/scheduler/scheduler').IHourlyCrawlingSchedule = {
        scheduleType: CrawlingScheduleType.HOURLY,
        scheduleConfig: { minute: 0 },
        isEnabled: false,
        createdBy: {} as any,
        lastUpdatedBy: {} as any,
      }
      expect(schedule.scheduleType).to.equal(CrawlingScheduleType.HOURLY)
      expect(schedule.isEnabled).to.be.false
    })

    it('should allow creating IMonthlyCrawlingSchedule', () => {
      const schedule: import('../../../../../src/modules/crawling_manager/schema/scheduler/scheduler').IMonthlyCrawlingSchedule = {
        scheduleType: CrawlingScheduleType.MONTHLY,
        scheduleConfig: { dayOfMonth: 1, hour: 0, minute: 0 },
        isEnabled: true,
        createdBy: {} as any,
        lastUpdatedBy: {} as any,
      }
      expect(schedule.scheduleType).to.equal(CrawlingScheduleType.MONTHLY)
    })

    it('should allow creating IOnceCrawlingSchedule', () => {
      const schedule: import('../../../../../src/modules/crawling_manager/schema/scheduler/scheduler').IOnceCrawlingSchedule = {
        scheduleType: CrawlingScheduleType.ONCE,
        scheduleConfig: { scheduledTime: new Date() },
        isEnabled: true,
        createdBy: {} as any,
        lastUpdatedBy: {} as any,
      }
      expect(schedule.scheduleType).to.equal(CrawlingScheduleType.ONCE)
    })
  })
})
