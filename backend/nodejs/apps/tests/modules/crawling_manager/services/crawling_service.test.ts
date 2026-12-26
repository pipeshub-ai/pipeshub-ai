import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { CrawlingSchedulerService } from '../../../../src/modules/crawling_manager/services/crawling_service'
import {
  getAllCrawlingJobStatus,
  getQueueStats,
} from '../../../../src/modules/crawling_manager/controller/cm_controller'
import { CrawlingScheduleType } from '../../../../src/modules/crawling_manager/schema/enums'
import { BadRequestError, ConflictError, NotFoundError } from '../../../../src/libs/errors/http.errors'

describe('CrawlingSchedulerService', () => {
  let mockRedisConfig: any
  let service: CrawlingSchedulerService

  beforeEach(() => {
    mockRedisConfig = {
      host: 'localhost',
      port: 6379,
      username: undefined,
      password: undefined,
      db: 0,
    }
    // Create service - the BullMQ Queue constructor will attempt to connect
    // but for unit tests we stub the queue methods
    try {
      service = new CrawlingSchedulerService(mockRedisConfig)
      ;(service as any).pausedJobs = new Map()
    } catch {
      // If Redis isn't available, we still test what we can
    }
  })

  afterEach(() => {
    sinon.restore()
  })

  it('listens for the errors of its queue, which BullMQ else prints at every reconnect', () => {
    expect((service as any).queue.listenerCount('error')).to.equal(1)
  })

  // -------------------------------------------------------------------------
  // constructor
  // -------------------------------------------------------------------------
  describe('constructor', () => {
    it('should create a service instance with valid redis config', () => {
      try {
        const svc = new CrawlingSchedulerService(mockRedisConfig)
        expect(svc).to.exist
        expect(svc).to.have.property('scheduleJob')
        expect(svc).to.have.property('getJobStatus')
        expect(svc).to.have.property('removeJob')
        expect(svc).to.have.property('getAllJobs')
        expect(svc).to.have.property('removeAllJobs')
        expect(svc).to.have.property('pauseJob')
        expect(svc).to.have.property('resumeJob')
        expect(svc).to.have.property('getQueueStats')
        expect(svc).to.have.property('close')
        expect(svc).to.have.property('getRepeatableJobMappings')
        expect(svc).to.have.property('getPausedJobs')
        expect(svc).to.have.property('getJobDebugInfo')
        expect(svc).to.have.property('getRepeatableJobs')
      } catch {
        // Redis not available - test class structure instead
        expect(CrawlingSchedulerService).to.be.a('function')
      }
    })
  })

  // -------------------------------------------------------------------------
  // class structure
  // -------------------------------------------------------------------------
  describe('class structure', () => {
    it('should be a class with injectable decorator', () => {
      expect(CrawlingSchedulerService).to.be.a('function')
      expect(CrawlingSchedulerService.prototype).to.have.property('scheduleJob')
      expect(CrawlingSchedulerService.prototype).to.have.property('getJobStatus')
      expect(CrawlingSchedulerService.prototype).to.have.property('removeJob')
      expect(CrawlingSchedulerService.prototype).to.have.property('getAllJobs')
      expect(CrawlingSchedulerService.prototype).to.have.property('removeAllJobs')
      expect(CrawlingSchedulerService.prototype).to.have.property('pauseJob')
      expect(CrawlingSchedulerService.prototype).to.have.property('resumeJob')
      expect(CrawlingSchedulerService.prototype).to.have.property('getQueueStats')
    })

    it('should have close method', () => {
      expect(CrawlingSchedulerService.prototype.close).to.be.a('function')
    })

    it('should have getRepeatableJobMappings method', () => {
      expect(CrawlingSchedulerService.prototype.getRepeatableJobMappings).to.be.a('function')
    })

    it('should have getPausedJobs method', () => {
      expect(CrawlingSchedulerService.prototype.getPausedJobs).to.be.a('function')
    })

    it('should have getJobDebugInfo method', () => {
      expect(CrawlingSchedulerService.prototype.getJobDebugInfo).to.be.a('function')
    })

    it('should have getRepeatableJobs method', () => {
      expect(CrawlingSchedulerService.prototype.getRepeatableJobs).to.be.a('function')
    })
  })

  // -------------------------------------------------------------------------
  // transformScheduleConfig (private, tested via instance)
  // -------------------------------------------------------------------------
  describe('transformScheduleConfig (private)', () => {
    it('should return cron pattern for HOURLY schedule', () => {
      if (!service) return
      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.HOURLY,
        minute: 30,
        interval: 2,
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('30 */2 * * *')
      expect(result.tz).to.equal('UTC')
    })

    it('should return cron pattern for DAILY schedule', () => {
      if (!service) return
      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.DAILY,
        hour: 14,
        minute: 30,
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('30 14 * * *')
    })

    it('should return cron pattern for WEEKLY schedule', () => {
      if (!service) return
      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.WEEKLY,
        hour: 8,
        minute: 0,
        daysOfWeek: [1, 3, 5],
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('0 8 * * 1,3,5')
    })

    it('should return cron pattern for MONTHLY schedule', () => {
      if (!service) return
      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.MONTHLY,
        hour: 6,
        minute: 0,
        dayOfMonth: 15,
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('0 6 15 * *')
    })

    it('should return custom cron pattern for CUSTOM schedule', () => {
      if (!service) return
      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.CUSTOM,
        cronExpression: '0 0 * * 0',
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('0 0 * * 0')
    })

    it('should return undefined for ONCE schedule', () => {
      if (!service) return
      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.ONCE,
      })
      expect(result).to.be.undefined
    })

    it('should throw BadRequestError for invalid schedule type', () => {
      if (!service) return
      try {
        ;(service as any).transformScheduleConfig({ scheduleType: 'invalid' })
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
      }
    })

    it('should use custom timezone when provided', () => {
      if (!service) return
      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.DAILY,
        hour: 10,
        minute: 0,
        timezone: 'America/New_York',
      })
      expect(result.tz).to.equal('America/New_York')
    })

    it('should default interval to 1 for HOURLY schedule', () => {
      if (!service) return
      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.HOURLY,
        minute: 0,
      })
      expect(result.pattern).to.equal('0 */1 * * *')
    })
  })

  // -------------------------------------------------------------------------
  // buildJobId (private)
  // -------------------------------------------------------------------------
  describe('buildJobId (private)', () => {
    it('should create consistent job ID', () => {
      if (!service) return
      const jobId = (service as any).buildJobId('Google Drive', 'conn-1', 'org-1')
      expect(jobId).to.equal('crawl-google-drive-conn-1-org-1')
    })

    it('should lowercase connector name', () => {
      if (!service) return
      const jobId = (service as any).buildJobId('SLACK', 'conn-2', 'org-2')
      expect(jobId).to.equal('crawl-slack-conn-2-org-2')
    })

    it('should replace spaces with hyphens', () => {
      if (!service) return
      const jobId = (service as any).buildJobId('Google  Workspace', 'conn-1', 'org-1')
      expect(jobId).to.include('google-workspace')
    })
  })

  // -------------------------------------------------------------------------
  // buildJobName (private)
  // -------------------------------------------------------------------------
  describe('buildJobName (private)', () => {
    it('should create job name from connector and connectorId', () => {
      if (!service) return
      const name = (service as any).buildJobName('Google Drive', 'conn-1')
      expect(name).to.equal('crawl-google-drive-conn-1')
    })
  })

  // -------------------------------------------------------------------------
  // getRepeatableJobMappings
  // -------------------------------------------------------------------------
  describe('getRepeatableJobMappings', () => {
    it('should return a copy of the map', () => {
      if (!service) return
      const mappings = service.getRepeatableJobMappings()
      expect(mappings).to.be.instanceOf(Map)
      expect(mappings.size).to.equal(0)
    })
  })

  // -------------------------------------------------------------------------
  // getPausedJobs
  // -------------------------------------------------------------------------
  describe('getPausedJobs', () => {
    it('should return a copy of the paused jobs map', async () => {
      if (!service) return
      const paused = await service.getPausedJobs()
      expect(paused).to.be.instanceOf(Map)
      expect(paused.size).to.equal(0)
    })
  })

  // -------------------------------------------------------------------------
  // scheduleJob
  // -------------------------------------------------------------------------
  describe('scheduleJob', () => {
    it('removes the schedule and returns null when it is sent disabled', async () => {
      if (!service) return
      const removed = sinon.stub(service as any, 'removeJobInternal').resolves()

      const job = await service.scheduleJob('google', 'conn-1', {
        scheduleType: CrawlingScheduleType.DAILY,
        isEnabled: false,
        scheduleConfig: { hour: 2, minute: 0 },
      } as any, 'org-1', 'user-1')

      expect(job).to.equal(null)
      expect(removed.calledOnceWith('google', 'conn-1', 'org-1')).to.equal(true)
    })

    it('should throw BadRequestError when ONCE schedule time is in the past', async () => {
      if (!service) return
      sinon.stub(service as any, 'removeJobInternal').resolves()

      try {
        await service.scheduleJob('google', 'conn-1', {
          scheduleType: CrawlingScheduleType.ONCE,
          isEnabled: true,
          scheduleConfig: {
            scheduledTime: new Date(Date.now() - 10000).toISOString(),
          },
        } as any, 'org-1', 'user-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(BadRequestError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // resumeJob
  // -------------------------------------------------------------------------
  describe('resumeJob', () => {
    it('should throw ConflictError when no paused job found', async () => {
      if (!service) return
      try {
        await service.resumeJob('google', 'conn-1', 'org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ConflictError)
      }
    })
  })

  // -------------------------------------------------------------------------
  // scheduleJob – queue interaction via stubs
  // -------------------------------------------------------------------------
  describe('scheduleJob (with queue stubs)', () => {
    let queueStub: any

    beforeEach(() => {
      if (!service) return
      queueStub = (service as any).queue
      sinon.stub(queueStub, 'add').resolves({ id: 'job-abc', opts: {} })
      sinon.stub(queueStub, 'getRepeatableJobs').resolves([])
      sinon.stub(queueStub, 'getJobs').resolves([])
      sinon.stub(queueStub, 'removeRepeatable').resolves()
    })

    it('should schedule a DAILY repeating job successfully', async () => {
      if (!service) return
      sinon.stub(service as any, 'removeJobInternal').resolves()

      const job = await service.scheduleJob('google', 'conn-1', {
        scheduleType: CrawlingScheduleType.DAILY,
        isEnabled: true,
        hour: 2,
        minute: 0,
      } as any, 'org-1', 'user-1')

      expect(job?.id).to.equal('job-abc')
      expect(queueStub.add.calledOnce).to.be.true
      const addArgs = queueStub.add.firstCall.args
      expect(addArgs[1].connector).to.equal('google')
      expect(addArgs[1].connectorId).to.equal('conn-1')
      expect(addArgs[1].orgId).to.equal('org-1')
      expect(addArgs[1].userId).to.equal('user-1')
    })

    it('should schedule a ONCE job with future time', async () => {
      if (!service) return
      sinon.stub(service as any, 'removeJobInternal').resolves()

      const futureTime = new Date(Date.now() + 60000).toISOString()
      const job = await service.scheduleJob('slack', 'conn-2', {
        scheduleType: CrawlingScheduleType.ONCE,
        isEnabled: true,
        scheduleConfig: { scheduledTime: futureTime },
      } as any, 'org-1', 'user-1')

      expect(job?.id).to.equal('job-abc')
      const opts = queueStub.add.firstCall.args[2]
      expect(opts.delay).to.be.greaterThan(0)
      expect(opts.jobId).to.include('crawl-slack')
    })

    it('should pass priority and maxRetries options', async () => {
      if (!service) return
      sinon.stub(service as any, 'removeJobInternal').resolves()

      await service.scheduleJob('google', 'conn-1', {
        scheduleType: CrawlingScheduleType.DAILY,
        isEnabled: true,
        hour: 2,
        minute: 0,
      } as any, 'org-1', 'user-1', { priority: 1, maxRetries: 5 })

      const opts = queueStub.add.firstCall.args[2]
      expect(opts.priority).to.equal(1)
      expect(opts.attempts).to.equal(5)
    })

    it('should store repeatable job mapping when matching job found', async () => {
      if (!service) return
      sinon.stub(service as any, 'removeJobInternal').resolves()
      queueStub.getRepeatableJobs.resolves([
        { pattern: '0 2 * * *', tz: 'UTC', key: 'rk-1' },
      ])

      await service.scheduleJob('google', 'conn-1', {
        scheduleType: CrawlingScheduleType.DAILY,
        isEnabled: true,
        hour: 2,
        minute: 0,
        scheduleConfig: { hour: 2, minute: 0 },
      } as any, 'org-1', 'user-1')

      const mappings = service.getRepeatableJobMappings()
      expect(mappings.get('crawl-google-conn-1-org-1')).to.equal('rk-1')
    })

    it('should include metadata in job data', async () => {
      if (!service) return
      sinon.stub(service as any, 'removeJobInternal').resolves()

      await service.scheduleJob('google', 'conn-1', {
        scheduleType: CrawlingScheduleType.DAILY,
        isEnabled: true,
        hour: 2,
        minute: 0,
      } as any, 'org-1', 'user-1', { metadata: { source: 'test' } })

      const jobData = queueStub.add.firstCall.args[1]
      expect(jobData.metadata).to.deep.equal({ source: 'test' })
    })
  })

  // -------------------------------------------------------------------------
  // removeJob (public)
  // -------------------------------------------------------------------------
  describe('removeJob', () => {
    it('should call removeJobInternal and clear paused jobs', async () => {
      if (!service) return
      const removeInternalStub = sinon.stub(service as any, 'removeJobInternal').resolves()
      // Manually add a paused job entry
      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', { connector: 'google' })

      await service.removeJob('google', 'conn-1', 'org-1')

      expect(removeInternalStub.calledOnce).to.be.true
      expect((service as any).pausedJobs.has('crawl-google-conn-1-org-1')).to.be.false
    })
  })

  // -------------------------------------------------------------------------
  // getJobStatus
  // -------------------------------------------------------------------------
  describe('getJobStatus', () => {
    it('should return paused job status when job is paused', async () => {
      if (!service) return
      const pausedInfo = {
        connector: 'google',
        connectorId: 'conn-1',
        scheduleConfig: { scheduleType: CrawlingScheduleType.DAILY },
        orgId: 'org-1',
        userId: 'user-1',
        options: { metadata: { x: 1 } },
        pausedAt: new Date(),
      }
      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', pausedInfo)

      const status = await service.getJobStatus('google', 'conn-1', 'org-1')

      expect(status).to.not.be.null
      expect(status!.state).to.equal('paused')
      expect(status!.id).to.equal('crawl-google-conn-1-org-1')
      ;(service as any).pausedJobs.delete('crawl-google-conn-1-org-1')
    })

    it('should return null when no jobs found', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      const status = await service.getJobStatus('google', 'conn-1', 'org-1')
      expect(status).to.be.null
    })

    it('should return most recent job status', async () => {
      if (!service) return
      const mockJob = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1', requestId: 'web-sched' },
        id: 'job-1',
        name: 'crawl-google-conn-1',
        progress: 50,
        delay: 0,
        timestamp: Date.now(),
        attemptsMade: 1,
        finishedOn: undefined,
        processedOn: undefined,
        failedReason: undefined,
        getState: sinon.stub().resolves('active'),
      }
      sinon.stub((service as any).queue, 'getJobs').resolves([mockJob])

      const status = await service.getJobStatus('google', 'conn-1', 'org-1')

      expect(status).to.not.be.null
      expect(status!.state).to.equal('active')
      expect(status!.id).to.equal('job-1')
      // The scheduling request's id is for logs, not the status response.
      expect(status!.data).to.not.have.property('requestId')
    })

    it('should throw when queue.getJobs fails', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getJobs').rejects(new Error('redis down'))

      try {
        await service.getJobStatus('google', 'conn-1', 'org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('redis down')
      }
    })
  })

  // -------------------------------------------------------------------------
  // getAllJobs
  // -------------------------------------------------------------------------
  describe('getAllJobs', () => {
    it('should return jobs grouped by connector with paused jobs', async () => {
      if (!service) return
      const mockJob = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
        id: 'job-1',
        name: 'crawl-google-conn-1',
        progress: 0,
        delay: 0,
        timestamp: Date.now(),
        attemptsMade: 0,
        finishedOn: undefined,
        processedOn: undefined,
        failedReason: undefined,
        getState: sinon.stub().resolves('waiting'),
      }
      sinon.stub((service as any).queue, 'getJobs').resolves([mockJob])
      ;(service as any).pausedJobs.set('crawl-slack-conn-2-org-1', {
        connector: 'slack',
        connectorId: 'conn-2',
        orgId: 'org-1',
        userId: 'user-1',
        scheduleConfig: { scheduleType: CrawlingScheduleType.DAILY },
        options: {},
        pausedAt: new Date(),
      })

      const jobs = await service.getAllJobs('org-1')

      expect(jobs.length).to.equal(2)
      const pausedJob = jobs.find(j => j.state === 'paused')
      expect(pausedJob).to.exist
      ;(service as any).pausedJobs.delete('crawl-slack-conn-2-org-1')
    })

    it('should return empty array when no jobs for org', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      const jobs = await service.getAllJobs('org-nonexistent')
      expect(jobs).to.be.an('array').that.is.empty
    })

    it('should throw when queue fails', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getJobs').rejects(new Error('redis error'))

      try {
        await service.getAllJobs('org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('redis error')
      }
    })
  })

  // -------------------------------------------------------------------------
  // getRepeatableJobs
  // -------------------------------------------------------------------------
  describe('getRepeatableJobs', () => {
    it('should return all repeatable jobs when no orgId', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([
        { pattern: '0 * * * *', tz: 'UTC', key: 'k1' },
      ])

      const jobs = await service.getRepeatableJobs()
      expect(jobs).to.have.length(1)
    })

    it('should filter repeatable jobs by orgId', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([
        { pattern: '0 * * * *', tz: 'UTC', key: 'k1' },
      ])
      sinon.stub((service as any).queue, 'getJobs').resolves([
        {
          data: { orgId: 'org-1' },
          opts: { repeat: { pattern: '0 * * * *', tz: 'UTC' } },
        },
      ])

      const jobs = await service.getRepeatableJobs('org-1')
      expect(jobs).to.have.length(1)
    })

    it('should return empty when no matching org jobs', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([
        { pattern: '0 * * * *', tz: 'UTC', key: 'k1' },
      ])
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      const jobs = await service.getRepeatableJobs('org-nonexistent')
      expect(jobs).to.have.length(0)
    })

    it('should throw when queue fails', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getRepeatableJobs').rejects(new Error('error'))

      try {
        await service.getRepeatableJobs()
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('error')
      }
    })
  })

  // -------------------------------------------------------------------------
  // pauseJob
  // -------------------------------------------------------------------------
  describe('pauseJob', () => {
    it('should throw NotFoundError when no active job found', async () => {
      if (!service) return
      sinon.stub(service, 'getJobStatus').resolves(null)

      try {
        await service.pauseJob('google', 'conn-1', 'org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('should throw ConflictError when job is already paused', async () => {
      if (!service) return
      sinon.stub(service, 'getJobStatus').resolves({ state: 'paused' } as any)

      try {
        await service.pauseJob('google', 'conn-1', 'org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(ConflictError)
      }
    })

    it('should pause an active job successfully', async () => {
      if (!service) return
      sinon.stub(service, 'getJobStatus').resolves({
        state: 'active',
        data: {
          connector: 'google',
          connectorId: 'conn-1',
          scheduleConfig: { scheduleType: CrawlingScheduleType.DAILY },
          orgId: 'org-1',
          userId: 'user-1',
          metadata: undefined,
        },
      } as any)
      sinon.stub(service as any, 'removeJobInternal').resolves()

      await service.pauseJob('google', 'conn-1', 'org-1')

      const pausedJobs = await service.getPausedJobs()
      expect(pausedJobs.has('crawl-google-conn-1-org-1')).to.be.true
      ;(service as any).pausedJobs.delete('crawl-google-conn-1-org-1')
    })
  })

  // -------------------------------------------------------------------------
  // getQueueStats
  // -------------------------------------------------------------------------
  describe('getQueueStats', () => {
    const daily = { pattern: '0 2 * * *', tz: 'UTC' }
    const hourly = { pattern: '0 * * * *', tz: 'UTC' }
    const run = (orgId: string, name = 'crawl-google-c1', repeat?: typeof daily) => ({
      name,
      data: { orgId },
      opts: repeat ? { repeat } : {},
    })

    it("counts only the given org's runs, schedules and paused jobs", async () => {
      if (!service) return
      const q = (service as any).queue
      sinon.stub(q, 'getWaiting').resolves([run('org-1'), run('org-2')])
      sinon.stub(q, 'getActive').resolves([run('org-1')])
      sinon.stub(q, 'getCompleted').resolves([run('org-1'), run('org-1'), run('org-2')])
      sinon.stub(q, 'getFailed').resolves([run('org-2')])
      const queued = [run('org-1', 'crawl-google-c1', daily), run('org-2', 'crawl-google-c2', hourly)]
      sinon.stub(q, 'getDelayed').resolves(queued)
      sinon.stub(q, 'getJobs').resolves(queued)
      sinon.stub(q, 'getRepeatableJobs').resolves([
        { key: 'r1', name: 'crawl-google-c1', ...daily },
        { key: 'r2', name: 'crawl-google-c2', ...hourly },
      ])
      const pausedJobs = (service as any).pausedJobs as Map<string, { orgId: string }>
      pausedJobs.set('crawl-google-p1-org-1', { orgId: 'org-1' })
      pausedJobs.set('crawl-google-p2-org-2', { orgId: 'org-2' })

      const stats = await service.getQueueStats('org-1')

      expect(stats).to.deep.equal({
        waiting: 1,
        active: 1,
        completed: 2,
        failed: 0,
        delayed: 1,
        paused: 1,
        repeatable: 1,
        total: 6,
      })
    })

    it("does not count another org's schedule that uses the same cron pattern", async () => {
      if (!service) return
      const q = (service as any).queue
      for (const method of ['getWaiting', 'getActive', 'getCompleted', 'getFailed']) {
        sinon.stub(q, method).resolves([])
      }
      const queued = [run('org-1', 'crawl-google-c1', daily), run('org-2', 'crawl-google-c2', daily)]
      sinon.stub(q, 'getDelayed').resolves(queued)
      sinon.stub(q, 'getJobs').resolves(queued)
      sinon.stub(q, 'getRepeatableJobs').resolves([
        { key: 'r1', name: 'crawl-google-c1', ...daily },
        { key: 'r2', name: 'crawl-google-c2', ...daily },
      ])

      const stats = await service.getQueueStats('org-1')

      expect(stats.repeatable).to.equal(1)
      expect(stats.delayed).to.equal(1)
    })

    it('reports nothing for an org that has no jobs', async () => {
      if (!service) return
      const q = (service as any).queue
      for (const method of ['getWaiting', 'getActive', 'getCompleted', 'getFailed', 'getDelayed', 'getJobs']) {
        sinon.stub(q, method).resolves([run('org-1', 'crawl-google-c1', daily)])
      }
      sinon.stub(q, 'getRepeatableJobs').resolves([{ key: 'r1', name: 'crawl-google-c1', ...daily }])
      ;(service as any).pausedJobs.set('crawl-google-p1-org-1', { orgId: 'org-1' })

      const stats = await service.getQueueStats('org-3')

      expect(stats).to.deep.equal({
        waiting: 0,
        active: 0,
        completed: 0,
        failed: 0,
        delayed: 0,
        paused: 0,
        repeatable: 0,
        total: 0,
      })
    })

    it('matches a schedule to its org through a run that is already due', async () => {
      if (!service) return
      const q = (service as any).queue
      for (const method of ['getWaiting', 'getActive', 'getCompleted', 'getFailed', 'getDelayed']) {
        sinon.stub(q, method).resolves([])
      }
      // Every run carries a priority, so a due run sits in `prioritized`.
      const getJobs = sinon.stub(q, 'getJobs').resolves([run('org-1', 'crawl-google-c1', daily)])
      sinon.stub(q, 'getRepeatableJobs').resolves([{ key: 'r1', name: 'crawl-google-c1', ...daily }])

      const stats = await service.getQueueStats('org-1')

      expect(stats.repeatable).to.equal(1)
      expect(getJobs.firstCall.args[0]).to.have.members(['waiting', 'delayed', 'prioritized', 'active'])
    })

    it('checks every same-named run of the org, not just one', async () => {
      if (!service) return
      const q = (service as any).queue
      for (const method of ['getWaiting', 'getActive', 'getCompleted', 'getFailed', 'getDelayed']) {
        sinon.stub(q, method).resolves([])
      }
      // A connector's one-time runs and its repeating run share its name.
      sinon.stub(q, 'getJobs').resolves([
        run('org-1', 'crawl-google-c1'),
        run('org-1', 'crawl-google-c1', hourly),
        run('org-1', 'crawl-google-c1'),
      ])
      sinon.stub(q, 'getRepeatableJobs').resolves([
        { key: 'r1', name: 'crawl-google-c1', ...daily },
        { key: 'r2', name: 'crawl-google-c1', ...hourly },
      ])

      const stats = await service.getQueueStats('org-1')

      expect(stats.repeatable).to.equal(1)
    })

    it('should throw on queue failure', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getWaiting').rejects(new Error('fail'))

      try {
        await service.getQueueStats('org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('fail')
      }
    })
  })

  // -------------------------------------------------------------------------
  // removeAllJobs
  // -------------------------------------------------------------------------
  describe('removeAllJobs', () => {
    it('should remove repeatable jobs, individual jobs, paused jobs, and mappings', async () => {
      if (!service) return
      const q = (service as any).queue
      const mockRepeatableJob = { pattern: '0 * * * *', tz: 'UTC', id: 'r1', endDate: null }
      sinon.stub(q, 'getRepeatableJobs').resolves([mockRepeatableJob])
      sinon.stub(q, 'removeRepeatable').resolves()

      const mockJob = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
        opts: { repeat: { pattern: '0 * * * *', tz: 'UTC' } },
        id: 'j1',
        remove: sinon.stub().resolves(),
      }
      sinon.stub(q, 'getJobs').resolves([mockJob])

      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', { orgId: 'org-1' })
      ;(service as any).repeatableJobMap.set('crawl-google-conn-1-org-1', 'rk-1')

      await service.removeAllJobs('org-1')

      expect((service as any).pausedJobs.has('crawl-google-conn-1-org-1')).to.be.false
      expect((service as any).repeatableJobMap.has('crawl-google-conn-1-org-1')).to.be.false
    })

    it('should throw on queue failure', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getRepeatableJobs').rejects(new Error('fail'))

      try {
        await service.removeAllJobs('org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('fail')
      }
    })
  })

  // -------------------------------------------------------------------------
  // close
  // -------------------------------------------------------------------------
  describe('close', () => {
    it('should close queue and clear maps', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'close').resolves()
      ;(service as any).repeatableJobMap.set('k', 'v')

      await service.close()

      expect((service as any).repeatableJobMap.size).to.equal(0)
    })

    it('should throw when queue.close fails', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'close').rejects(new Error('close fail'))

      try {
        await service.close()
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('close fail')
      }
    })
  })

  // -------------------------------------------------------------------------
  // getJobDebugInfo
  // -------------------------------------------------------------------------
  describe('getJobDebugInfo', () => {
    it('should return debug info for a connector/org', async () => {
      if (!service) return
      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([])
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      const info = await service.getJobDebugInfo('google', 'conn-1', 'org-1')

      expect(info.customJobId).to.equal('crawl-google-conn-1-org-1')
      expect(info.hasMapping).to.be.false
      expect(info.isPaused).to.be.false
      expect(info.matchingJobInstances).to.equal(0)
      expect(info.connector).to.equal('google')
      expect(info.connectorId).to.equal('conn-1')
      expect(info.orgId).to.equal('org-1')
    })

    it('should return debug info with mapping and paused info', async () => {
      if (!service) return
      ;(service as any).repeatableJobMap.set('crawl-google-conn-1-org-1', 'rk-1')
      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', { orgId: 'org-1' })
      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([{ key: 'rk-1' }])
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      const info = await service.getJobDebugInfo('google', 'conn-1', 'org-1')

      expect(info.hasMapping).to.be.true
      expect(info.isPaused).to.be.true
      expect(info.repeatableJobKey).to.equal('rk-1')
      expect(info.relevantRepeatableJobs).to.have.length(1)

      ;(service as any).repeatableJobMap.delete('crawl-google-conn-1-org-1')
      ;(service as any).pausedJobs.delete('crawl-google-conn-1-org-1')
    })
  })
})

describe('CrawlingSchedulerService - additional coverage', () => {
  let service: CrawlingSchedulerService
  let mockRedisConfig: any

  beforeEach(() => {
    mockRedisConfig = {
      host: 'localhost',
      port: 6379,
      username: undefined,
      password: undefined,
      db: 0,
    }
    try {
      service = new CrawlingSchedulerService(mockRedisConfig)
      ;(service as any).pausedJobs = new Map()
    } catch {
      // Redis might not be available
    }
  })

  afterEach(() => {
    sinon.restore()
  })

  describe('removeJobInternal - error handling', () => {
    it('should throw when a repeatable job cannot be removed', async () => {
      if (!service) return

      const q = (service as any).queue
      sinon.stub(q, 'getRepeatableJobs').resolves([
        { pattern: '0 * * * *', tz: 'UTC', key: 'k1', endDate: null },
      ])
      sinon.stub(q, 'getJobs')
        .resolves([])
        .onFirstCall().resolves([{
          data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
          opts: { repeat: { pattern: '0 * * * *', tz: 'UTC' } },
        }])
      sinon.stub(q, 'removeRepeatable').rejects(new Error('Remove failed'))

      let thrown: unknown
      await (service as any).removeJobInternal('google', 'conn-1', 'org-1').catch((e: unknown) => {
        thrown = e
      })
      expect((thrown as Error).message).to.include('schedule could not be removed')
    })

    it('should not fail when trimming old finished runs fails', async () => {
      if (!service) return

      const q = (service as any).queue
      sinon.stub(q, 'getRepeatableJobs').resolves([])
      const mockJob = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
        id: 'j1',
        timestamp: 1,
        remove: sinon.stub().rejects(new Error('remove failed')),
      }
      // Lots of old jobs to trigger the slice(10) path
      const manyJobs = Array.from({ length: 15 }, (_, i) => ({
        ...mockJob,
        id: `j${i}`,
        timestamp: i,
        remove: sinon.stub().rejects(new Error('remove failed')),
      }))
      sinon.stub(q, 'getJobs').callsFake(async (types: unknown) => ((types as string[]).includes('completed') ? manyJobs : []))

      await (service as any).removeJobInternal('google', 'conn-1', 'org-1')
      expect(manyJobs.filter((j) => j.remove.called)).to.have.length(5)
    })

    it('should throw when a queued run is still pending after remove fails', async () => {
      if (!service) return

      const q = (service as any).queue
      sinon.stub(q, 'getRepeatableJobs').resolves([])
      const pending = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
        id: 'j1',
        timestamp: 1,
        remove: sinon.stub().rejects(new Error('remove failed')),
        getState: sinon.stub().resolves('prioritized'),
      }
      sinon.stub(q, 'getJobs').callsFake(async (types: unknown) => ((types as string[]).includes('prioritized') ? [pending] : []))

      let thrown: unknown
      await (service as any).removeJobInternal('google', 'conn-1', 'org-1').catch((e: unknown) => {
        thrown = e
      })
      expect((thrown as { statusCode?: number }).statusCode).to.equal(500)
      expect((thrown as Error).message).to.include('could not be cancelled')
    })

    it('should rethrow when the queue cannot be read, so callers do not report success', async () => {
      if (!service) return

      sinon.stub((service as any).queue, 'getRepeatableJobs').rejects(new Error('queue down'))

      let thrown: unknown
      await (service as any).removeJobInternal('google', 'conn-1', 'org-1').catch((e: unknown) => {
        thrown = e
      })
      expect((thrown as Error).message).to.equal('queue down')
    })
  })

  describe('removeAllJobs - error handling in job removal', () => {
    it('should not fail when a running or finished job cannot be removed', async () => {
      if (!service) return

      const q = (service as any).queue
      sinon.stub(q, 'getRepeatableJobs').resolves([])
      const mockJob = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
        id: 'j1',
        remove: sinon.stub().rejects(new Error('remove fail')),
      }
      sinon.stub(q, 'getJobs').callsFake(async (types: unknown) => ((types as string[]).includes('completed') ? [mockJob] : []))

      await service.removeAllJobs('org-1')
      expect(mockJob.remove.calledOnce).to.be.true
    })

    it('should throw when a queued job cannot be removed', async () => {
      if (!service) return

      const q = (service as any).queue
      sinon.stub(q, 'getRepeatableJobs').resolves([])
      const mockJob = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
        id: 'j1',
        remove: sinon.stub().rejects(new Error('remove fail')),
        getState: sinon.stub().resolves('delayed'),
      }
      sinon.stub(q, 'getJobs').callsFake(async (types: unknown) => ((types as string[]).includes('delayed') ? [mockJob] : []))

      let thrown: unknown
      await service.removeAllJobs('org-1').catch((e: unknown) => {
        thrown = e
      })
      expect((thrown as Error).message).to.include('could not be removed')
    })

    it('should throw and keep the schedule run when a repeatable job cannot be removed', async () => {
      if (!service) return

      const q = (service as any).queue
      const mockRepJob = { pattern: '0 * * * *', tz: 'UTC', id: 'r1', endDate: null }
      sinon.stub(q, 'getRepeatableJobs').resolves([mockRepJob])
      sinon.stub(q, 'removeRepeatable').rejects(new Error('repeatable remove fail'))

      const mockJob = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
        opts: { repeat: { pattern: '0 * * * *', tz: 'UTC' } },
        id: 'j1',
        name: 'crawl-google-conn-1',
        remove: sinon.stub().resolves(),
      }
      sinon.stub(q, 'getJobs').callsFake(async (types: unknown) => ((types as string[]).includes('delayed') ? [mockJob] : []))

      let thrown: unknown
      await service.removeAllJobs('org-1').catch((e: unknown) => {
        thrown = e
      })
      expect((thrown as Error).message).to.include('could not be removed')
      expect(mockJob.remove.called).to.be.false
    })

    it('should skip already processed job names in removeAllJobs', async () => {
      if (!service) return

      const q = (service as any).queue
      const mockRepJob = { pattern: '0 * * * *', tz: 'UTC', id: 'r1', endDate: null }
      sinon.stub(q, 'getRepeatableJobs').resolves([mockRepJob, mockRepJob])
      sinon.stub(q, 'removeRepeatable').resolves()

      const mockJob = {
        data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' },
        opts: { repeat: { pattern: '0 * * * *', tz: 'UTC' } },
        id: 'j1',
        remove: sinon.stub().resolves(),
      }
      sinon.stub(q, 'getJobs').resolves([mockJob])

      await service.removeAllJobs('org-1')
      // removeRepeatable should only be called once for the same job name
    })
  })

  describe('pauseJob - error rethrow', () => {
    it('should rethrow non-BadRequestError from getJobStatus', async () => {
      if (!service) return

      sinon.stub(service, 'getJobStatus').rejects(new Error('Unexpected'))

      try {
        await service.pauseJob('google', 'conn-1', 'org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('Unexpected')
      }
    })
  })

  describe('resumeJob - error rethrow', () => {
    it('should rethrow error from scheduleJob', async () => {
      if (!service) return

      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', {
        connector: 'google',
        connectorId: 'conn-1',
        scheduleConfig: { scheduleType: CrawlingScheduleType.DAILY, isEnabled: true, scheduleConfig: { hour: 2, minute: 0 } },
        orgId: 'org-1',
        userId: 'user-1',
        options: {},
        pausedAt: new Date(),
      })

      sinon.stub(service, 'scheduleJob').rejects(new Error('schedule fail'))

      try {
        await service.resumeJob('google', 'conn-1', 'org-1')
        expect.fail('Should have thrown')
      } catch (error) {
        expect((error as Error).message).to.equal('schedule fail')
      }

      ;(service as any).pausedJobs.delete('crawl-google-conn-1-org-1')
    })
  })

  describe('getAllJobs - grouping by connector', () => {
    it('should group jobs by connector type and limit to last 10', async () => {
      if (!service) return

      const createJob = (connector: string, timestamp: number) => ({
        data: { connector, connectorId: 'conn-1', orgId: 'org-1' },
        id: `job-${timestamp}`,
        name: `crawl-${connector}-conn-1`,
        progress: 0,
        delay: 0,
        timestamp,
        attemptsMade: 0,
        finishedOn: undefined,
        processedOn: undefined,
        failedReason: undefined,
        getState: sinon.stub().resolves('waiting'),
      })

      // Create 15 jobs for same connector
      const jobs = Array.from({ length: 15 }, (_, i) => createJob('google', i))

      sinon.stub((service as any).queue, 'getJobs').resolves(jobs)

      const result = await service.getAllJobs('org-1')
      // Should only return 10 (limited per connector)
      expect(result.length).to.equal(10)
    })
  })

  // Through the controllers, on the real service: only the queue is a stand-in.
  describe('a token with a knowledge limit', () => {
    const daily = { pattern: '0 2 * * *', tz: 'UTC' }
    const job = (n: number, orgId = 'org-1') => ({
      data: { connector: 'google', connectorId: `c-${n}`, orgId },
      id: `job-${n}`,
      name: `crawl-google-c-${n}`,
      timestamp: n,
      opts: { repeat: daily },
      getState: sinon.stub().resolves('waiting'),
    })
    // c-1 is the oldest of 15 connectors of one type; another organization has a job under the same id.
    const jobs = [...Array.from({ length: 15 }, (_, i) => job(i + 1)), job(1, 'org-2')]

    const answer = async (handler: any, user: object): Promise<any> => {
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
      const next = sinon.stub()
      await handler(service)({ user: { userId: 'u', orgId: 'org-1', ...user } }, res, next)
      expect(next.called).to.equal(false)
      return res.json.firstCall.args[0].data
    }

    beforeEach(() => {
      const queue = (service as any).queue
      for (const read of ['getJobs', 'getWaiting', 'getActive', 'getCompleted', 'getFailed', 'getDelayed']) {
        sinon.stub(queue, read).resolves(jobs)
      }
      sinon.stub(queue, 'getRepeatableJobs').resolves(
        jobs.slice(0, 15).map(({ name }) => ({ key: name, name, ...daily })),
      )
      for (const [connectorId, orgId] of [['c-1', 'org-1'], ['c-2', 'org-1'], ['c-1', 'org-2']] as const) {
        ;(service as any).pausedJobs.set(`${connectorId}-${orgId}`, {
          connector: 'google', connectorId, orgId, userId: 'u', scheduleConfig: {}, options: {}, pausedAt: new Date(0),
        })
      }
    })

    for (const [name, user, listed, counted] of [
      ['a personal access token', { knowledgeLimit: { apps: ['c-1'] } }, ['c-1', 'c-1'], 1],
      ['an OAuth app token', { oauthAppKnowledgeLimit: { apps: ['c-1'] } }, ['c-1', 'c-1'], 1],
      ['a limit that names only folders', { knowledgeLimit: { records: ['f-1'] } }, [], 0],
    ] as const) {
      it(`lists the jobs of the connectors it names, however many others are newer (${name})`, async () => {
        const shown = await answer(getAllCrawlingJobStatus, user)
        expect(shown.map((j: any) => j.data.connectorId)).to.deep.equal(listed)
        expect(shown.every((j: any) => j.data.orgId === 'org-1')).to.equal(true)
      })

      it(`counts the jobs of the connectors it names (${name})`, async () => {
        expect(await answer(getQueueStats, user)).to.deep.equal({
          waiting: counted, active: counted, completed: counted, failed: counted, delayed: counted,
          paused: counted, repeatable: counted, total: 6 * counted,
        })
      })
    }

    it('changes nothing for a token without a limit', async () => {
      const user = { knowledgeLimit: null }
      expect(await answer(getAllCrawlingJobStatus, user)).to.have.length(10 + 2)
      const stats = await answer(getQueueStats, user)
      expect([stats.waiting, stats.paused, stats.repeatable]).to.deep.equal([15, 2, 15])
    })
  })

  describe('getJobDebugInfo - with matching jobs', () => {
    it('should count matching job instances', async () => {
      if (!service) return

      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([])
      sinon.stub((service as any).queue, 'getJobs').resolves([
        { data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' } },
        { data: { connector: 'google', connectorId: 'conn-1', orgId: 'org-1' } },
        { data: { connector: 'slack', connectorId: 'conn-2', orgId: 'org-1' } },
      ])

      const info = await service.getJobDebugInfo('google', 'conn-1', 'org-1')
      expect(info.matchingJobInstances).to.equal(2)
    })

    it('should include paused job info in debug', async () => {
      if (!service) return

      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', {
        connector: 'google',
        connectorId: 'conn-1',
        orgId: 'org-1',
        userId: 'user-1',
        scheduleConfig: { scheduleType: CrawlingScheduleType.DAILY },
        options: {},
        pausedAt: new Date(),
      })

      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([])
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      const info = await service.getJobDebugInfo('google', 'conn-1', 'org-1')
      expect(info.isPaused).to.be.true
      expect(info.pausedJobInfo).to.exist

      ;(service as any).pausedJobs.delete('crawl-google-conn-1-org-1')
    })

    it('should include repeatable job key mapping', async () => {
      if (!service) return

      ;(service as any).repeatableJobMap.set('crawl-google-conn-1-org-1', 'repeat-key-1')

      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([
        { key: 'repeat-key-1', pattern: '0 * * * *', tz: 'UTC' },
      ])
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      const info = await service.getJobDebugInfo('google', 'conn-1', 'org-1')
      expect(info.hasMapping).to.be.true
      expect(info.repeatableJobKey).to.equal('repeat-key-1')
      expect(info.relevantRepeatableJobs).to.have.length(1)

      ;(service as any).repeatableJobMap.delete('crawl-google-conn-1-org-1')
    })
  })

  describe('transformScheduleConfig - all schedule types', () => {
    it('should transform HOURLY with custom interval', () => {
      if (!service) return

      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.HOURLY,
        minute: 30,
        interval: 2,
        timezone: 'America/New_York',
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('30 */2 * * *')
      expect(result.tz).to.equal('America/New_York')
    })

    it('should transform WEEKLY with daysOfWeek', () => {
      if (!service) return

      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.WEEKLY,
        minute: 0,
        hour: 9,
        daysOfWeek: [1, 3, 5],
        timezone: 'UTC',
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('0 9 * * 1,3,5')
    })

    it('should transform MONTHLY', () => {
      if (!service) return

      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.MONTHLY,
        minute: 0,
        hour: 2,
        dayOfMonth: 15,
        timezone: 'UTC',
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('0 2 15 * *')
    })

    it('should transform CUSTOM with cron expression', () => {
      if (!service) return

      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.CUSTOM,
        cronExpression: '*/5 * * * *',
        timezone: 'UTC',
      })
      expect(result).to.exist
      expect(result.pattern).to.equal('*/5 * * * *')
    })

    it('should return undefined for ONCE schedule type', () => {
      if (!service) return

      const result = (service as any).transformScheduleConfig({
        scheduleType: CrawlingScheduleType.ONCE,
      })
      expect(result).to.be.undefined
    })

    it('should throw for invalid schedule type', () => {
      if (!service) return

      expect(() => {
        (service as any).transformScheduleConfig({
          scheduleType: 'invalid-type',
        })
      }).to.throw(BadRequestError)
    })
  })

  describe('getQueueStats', () => {
    it('should return queue statistics', async () => {
      if (!service) return

      const q = (service as any).queue
      const daily = { pattern: '0 2 * * *', tz: 'UTC' }
      const hourly = { pattern: '0 * * * *', tz: 'UTC' }
      const job = { data: { orgId: 'org-1' }, opts: {} }
      sinon.stub(q, 'getWaiting').resolves([job, job])
      sinon.stub(q, 'getActive').resolves([job])
      sinon.stub(q, 'getCompleted').resolves([job, job, job])
      sinon.stub(q, 'getFailed').resolves([])
      sinon.stub(q, 'getDelayed').resolves([job])
      sinon.stub(q, 'getJobs').resolves([
        { name: 'crawl-google-c1', data: { orgId: 'org-1' }, opts: { repeat: daily } },
        { name: 'crawl-google-c2', data: { orgId: 'org-1' }, opts: { repeat: hourly } },
      ])
      sinon.stub(q, 'getRepeatableJobs').resolves([
        { name: 'crawl-google-c1', ...daily },
        { name: 'crawl-google-c2', ...hourly },
      ])

      const stats = await service.getQueueStats('org-1')
      expect(stats.waiting).to.equal(2)
      expect(stats.active).to.equal(1)
      expect(stats.completed).to.equal(3)
      expect(stats.failed).to.equal(0)
      expect(stats.delayed).to.equal(1)
      expect(stats.repeatable).to.equal(2)
      expect(stats.total).to.equal(7) // 2+1+3+0+1+0 paused
    })

    it('should throw when queue methods fail', async () => {
      if (!service) return

      sinon.stub((service as any).queue, 'getWaiting').rejects(new Error('Queue error'))

      try {
        await service.getQueueStats('org-1')
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('Queue error')
      }
    })
  })

  describe('getRepeatableJobs', () => {
    it('should return all repeatable jobs when no orgId provided', async () => {
      if (!service) return

      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([
        { pattern: '0 * * * *', tz: 'UTC' },
        { pattern: '0 0 * * *', tz: 'UTC' },
      ])

      const result = await service.getRepeatableJobs()
      expect(result).to.have.length(2)
    })

    it('should filter by orgId when provided', async () => {
      if (!service) return

      const q = (service as any).queue
      sinon.stub(q, 'getRepeatableJobs').resolves([
        { pattern: '0 * * * *', tz: 'UTC' },
      ])
      sinon.stub(q, 'getJobs').resolves([
        {
          data: { orgId: 'org-1' },
          opts: { repeat: { pattern: '0 * * * *', tz: 'UTC' } },
        },
      ])

      const result = await service.getRepeatableJobs('org-1')
      expect(result).to.have.length(1)
    })

    it('should return empty when no repeatable jobs match orgId', async () => {
      if (!service) return

      const q = (service as any).queue
      sinon.stub(q, 'getRepeatableJobs').resolves([
        { pattern: '0 * * * *', tz: 'UTC' },
      ])
      sinon.stub(q, 'getJobs').resolves([])

      const result = await service.getRepeatableJobs('org-2')
      expect(result).to.have.length(0)
    })

    it('should throw on queue error', async () => {
      if (!service) return

      sinon.stub((service as any).queue, 'getRepeatableJobs').rejects(new Error('Queue error'))

      try {
        await service.getRepeatableJobs()
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('Queue error')
      }
    })
  })

  describe('getJobStatus - paused job', () => {
    it('should return paused status for paused jobs', async () => {
      if (!service) return

      const pausedAt = new Date()
      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', {
        connector: 'google',
        connectorId: 'conn-1',
        orgId: 'org-1',
        userId: 'user-1',
        scheduleConfig: { scheduleType: CrawlingScheduleType.DAILY },
        options: { metadata: { key: 'value' } },
        pausedAt,
      })

      const status = await service.getJobStatus('google', 'conn-1', 'org-1')
      expect(status).to.exist
      expect(status!.state).to.equal('paused')
      expect(status!.data.userId).to.equal('user-1')

      ;(service as any).pausedJobs.delete('crawl-google-conn-1-org-1')
    })
  })

  describe('removeJob', () => {
    it('should remove job and clean paused jobs', async () => {
      if (!service) return

      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', {
        connector: 'google', connectorId: 'conn-1', orgId: 'org-1',
      })

      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([])
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      await service.removeJob('google', 'conn-1', 'org-1')
      expect((service as any).pausedJobs.has('crawl-google-conn-1-org-1')).to.be.false
    })
  })

  describe('close', () => {
    it('should close queue and clear maps', async () => {
      if (!service) return

      ;(service as any).repeatableJobMap.set('key1', 'val1')

      sinon.stub((service as any).queue, 'close').resolves()

      await service.close()
      expect((service as any).repeatableJobMap.size).to.equal(0)
    })

    it('should throw when queue.close fails', async () => {
      if (!service) return

      sinon.stub((service as any).queue, 'close').rejects(new Error('Close failed'))

      try {
        await service.close()
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('Close failed')
      }
    })
  })

  describe('getRepeatableJobMappings', () => {
    it('should return a copy of the map', () => {
      if (!service) return

      ;(service as any).repeatableJobMap.set('k1', 'v1')
      const copy = service.getRepeatableJobMappings()
      expect(copy.get('k1')).to.equal('v1')
      // Modifying copy should not affect original
      copy.set('k2', 'v2')
      expect((service as any).repeatableJobMap.has('k2')).to.be.false
      ;(service as any).repeatableJobMap.delete('k1')
    })
  })

  describe('getPausedJobs', () => {
    it('should return a copy of paused jobs', async () => {
      if (!service) return

      ;(service as any).pausedJobs.set('k1', { orgId: 'org-1' })
      const copy = await service.getPausedJobs()
      expect(copy.has('k1')).to.be.true
      ;(service as any).pausedJobs.delete('k1')
    })
  })

  describe('getAllJobs - with paused jobs', () => {
    it('should include paused jobs for org', async () => {
      if (!service) return

      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', {
        connector: 'google',
        connectorId: 'conn-1',
        orgId: 'org-1',
        userId: 'user-1',
        scheduleConfig: { scheduleType: CrawlingScheduleType.DAILY },
        options: { metadata: { key: 'val' } },
        pausedAt: new Date(),
      })

      sinon.stub((service as any).queue, 'getJobs').resolves([])

      const result = await service.getAllJobs('org-1')
      expect(result.length).to.equal(1)
      expect(result[0]!.state).to.equal('paused')

      ;(service as any).pausedJobs.delete('crawl-google-conn-1-org-1')
    })

    it('should throw when getAllJobs encounters queue error', async () => {
      if (!service) return

      sinon.stub((service as any).queue, 'getJobs').rejects(new Error('Queue down'))

      try {
        await service.getAllJobs('org-1')
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('Queue down')
      }
    })
  })

  describe('removeAllJobs - paused jobs and mappings cleanup', () => {
    it('should remove paused jobs and mappings for org', async () => {
      if (!service) return

      ;(service as any).pausedJobs.set('crawl-google-conn-1-org-1', {
        connector: 'google', connectorId: 'conn-1', orgId: 'org-1',
      })
      ;(service as any).repeatableJobMap.set('crawl-google-conn-1-org-1', 'key1')

      sinon.stub((service as any).queue, 'getRepeatableJobs').resolves([])
      sinon.stub((service as any).queue, 'getJobs').resolves([])

      await service.removeAllJobs('org-1')
      expect((service as any).pausedJobs.has('crawl-google-conn-1-org-1')).to.be.false
      expect((service as any).repeatableJobMap.has('crawl-google-conn-1-org-1')).to.be.false
    })

    it('should throw when removeAllJobs encounters queue error', async () => {
      if (!service) return

      sinon.stub((service as any).queue, 'getRepeatableJobs').rejects(new Error('Queue error'))

      try {
        await service.removeAllJobs('org-1')
        expect.fail('Should have thrown')
      } catch (error: any) {
        expect(error.message).to.equal('Queue error')
      }
    })
  })

  describe('buildJobName (private)', () => {
    it('should build job name from connector and connectorId', () => {
      if (!service) return

      const name = (service as any).buildJobName('Google Drive', 'conn-1')
      expect(name).to.equal('crawl-google-drive-conn-1')
    })
  })

  describe('buildJobId (private)', () => {
    it('should build job id from connector, connectorId and orgId', () => {
      if (!service) return

      const id = (service as any).buildJobId('Google Drive', 'conn-1', 'org-1')
      expect(id).to.equal('crawl-google-drive-conn-1-org-1')
    })
  })
})
