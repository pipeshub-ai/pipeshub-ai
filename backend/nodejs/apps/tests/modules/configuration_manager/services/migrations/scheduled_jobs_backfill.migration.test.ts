import { casViaSet } from '../../../../helpers/mock-kv-store';
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { ScheduledJobsBackfillMigration } from '../../../../../src/modules/configuration_manager/services/migrations/scheduled_jobs_backfill.migration';
import { configPaths } from '../../../../../src/modules/configuration_manager/paths/paths';
import * as connectorUtils from '../../../../../src/modules/tokens_manager/utils/connector.utils';
import * as createJwt from '../../../../../src/libs/utils/createJwt';
import { Logger } from '../../../../../src/libs/services/logger.service';
import { KeyValueStoreService } from '../../../../../src/libs/services/keyValueStore.service';
import { CrawlingSchedulerService } from '../../../../../src/modules/crawling_manager/services/crawling_service';
import { createFakeRedisProvider, stubGetRedisProvider } from '../../../../helpers/fake-redis-provider';

const makeLogger = () => ({
  info: sinon.stub(),
  error: sinon.stub(),
  debug: sinon.stub(),
  warn: sinon.stub(),
});

const makeKvStore = (existingFlag: string | null = null) => ({
  get: sinon.stub().resolves(existingFlag),
  set: sinon.stub().resolves(),
  compareAndSet: casViaSet(),
});

const makeScheduler = (overrides: Partial<any> = {}) => ({
  scheduleJob: sinon.stub().resolves({ id: 'job-1' }),
  removeJob: sinon.stub().resolves(),
  getJobStatus: sinon.stub().resolves(null),
  listReconcilesPending: sinon.stub().resolves([]),
  clearReconcilePending: sinon.stub().resolves(),
  removeJobsForConnector: sinon.stub().resolves(),
  upsertRepeatingSchedule: sinon.stub().resolves('scheduled'),
  removeConnectorSchedules: sinon.stub().resolves(true),
  ...overrides,
});

const makeAppConfig = (): any => ({
  connectorBackend: 'http://connector:8088',
  scopedJwtSecret: 'secret',
});

/** Simulate a single-page response (no more pages). */
const okEnumerationResponse = (items: any[]) => ({
  statusCode: 200,
  data: { success: true, items, hasMore: false },
});

/** Options that collapse backoff to a single no-delay attempt — used in
 * service-unavailable tests so they complete instantly. */
const noBackoff = { maxAttempts: 1, initialDelayMs: 0 };

const sampleScheduledItem = {
  connectorId: 'conn-1',
  type: 'Confluence',
  orgId: 'org-1',
  ownerUserId: '69cf5a063f9154c55dcf81cc',
  isActive: true,
  sync: {
    selectedStrategy: 'SCHEDULED',
    scheduledConfig: { intervalMinutes: 30, timezone: 'UTC' },
  },
};

describe('ScheduledJobsBackfillMigration', () => {
  let executeStub: sinon.SinonStub;
  let jwtStub: sinon.SinonStub;

  beforeEach(() => {
    executeStub = sinon.stub(connectorUtils, 'executeConnectorCommand');
    jwtStub = sinon
      .stub(createJwt, 'fetchConfigJwtGenerator')
      .returns('signed.jwt.token');
  });

  afterEach(() => sinon.restore());

  // ------------------------------------------------------------
  // Legacy BullMQ key sweep
  // ------------------------------------------------------------
  describe('legacy queue-prefix sweep', () => {
    it('only scans this queue, never every bull: key in the database', async () => {
      // `bull:` is BullMQ's *default* prefix, shared by every queue in the
      // database. A wildcard sweep would delete another service's jobs,
      // delayed work, and queue metadata if it shares this Redis.
      const provider = createFakeRedisProvider();
      stubGetRedisProvider(provider);
      const logger = makeLogger();
      const kv = makeKvStore(undefined);
      executeStub.resolves(okEnumerationResponse([]));

      // The shared fixture has no `redis` block; the sweep needs one, and
      // its best-effort try/catch would otherwise swallow the TypeError and
      // silently skip -- which is how this test first passed vacuously.
      const appConfig = {
        ...makeAppConfig(),
        redis: { host: 'localhost', port: 6379 },
      };

      await new ScheduledJobsBackfillMigration(
        logger as unknown as Logger,
        kv as unknown as KeyValueStoreService,
        makeScheduler() as unknown as CrawlingSchedulerService,
        appConfig,
      ).run();

      expect(provider.scanKeys.called).to.equal(true);
      const pattern = provider.scanKeys.firstCall.args[0];
      expect(pattern).to.equal('bull:crawling-scheduler:*');
      expect(pattern).to.not.equal('bull:*');
    });
  });

  // ------------------------------------------------------------
  // Flag-based skip
  // ------------------------------------------------------------
  describe('migration flag', () => {
    it('skips when flag is "true"', async () => {
      const logger = makeLogger();
      const kv = makeKvStore('true');
      const scheduler = makeScheduler();
      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();

      expect(kv.get.calledOnceWith(configPaths.connectorSyncScheduledJobsMigrationV2)).to.equal(true);
      expect(executeStub.called).to.equal(false);
      expect(scheduler.scheduleJob.called).to.equal(false);
      expect(kv.set.called).to.equal(false);
    });

    it('proceeds when flag is null', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.resolves(okEnumerationResponse([]));
      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();
      expect(executeStub.calledOnce).to.equal(true);
    });

    it('skips and alerts, without running, when the flag cannot be read', async () => {
      const logger = makeLogger();
      const kv = {
        get: sinon.stub().rejects(new Error('redis down')),
        set: sinon.stub().resolves(),
        compareAndSet: casViaSet(),
      };
      const scheduler = makeScheduler();
      executeStub.resolves(okEnumerationResponse([]));
      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();
      expect(executeStub.called).to.equal(false);
      expect(logger.error.calledOnce).to.equal(true);
      expect(kv.set.called).to.equal(false);
    });
  });

  // ------------------------------------------------------------
  // Successful schedule
  // ------------------------------------------------------------
  describe('repair pass (ignoreDoneFlag)', () => {
    it('recreates a missing job even after the migration has completed', async () => {
      const kv = makeKvStore('true');
      const scheduler = makeScheduler();
      executeStub.resolves(okEnumerationResponse([sampleScheduledItem]));
      const m = new ScheduledJobsBackfillMigration(
        makeLogger() as any, kv as any, scheduler as any, makeAppConfig(), noBackoff,
      );

      const result = await m.run({ ignoreDoneFlag: true });

      expect(kv.get.called).to.equal(false);
      expect(scheduler.scheduleJob.calledOnce).to.equal(true);
      expect(result.scheduled).to.equal(1);
    });

    it('leaves a connector that still has its job alone', async () => {
      const scheduler = makeScheduler({ getJobStatus: sinon.stub().resolves({ id: 'existing-job' }) });
      executeStub.resolves(okEnumerationResponse([sampleScheduledItem]));
      const m = new ScheduledJobsBackfillMigration(
        makeLogger() as any, makeKvStore('true') as any, scheduler as any, makeAppConfig(), noBackoff,
      );

      await m.run({ ignoreDoneFlag: true });

      expect(scheduler.scheduleJob.called).to.equal(false);
    });

    describe('a page that omitted connectors', () => {
      const OMITTED = 'Backfill page omitted connectors whose config could not be read';
      const partialPage = (extra: object = {}) => ({
        statusCode: 200,
        data: { success: true, items: [sampleScheduledItem], hasMore: false, partial: true, ...extra },
      });
      const omittedLine = (logger: ReturnType<typeof makeLogger>) =>
        logger.warn.getCalls().filter((call) => String(call.args[0]).startsWith(OMITTED));

      it('does not speak of a completion flag, which a repair pass does not have', async () => {
        const logger = makeLogger();
        executeStub.resolves(partialPage());

        const result = await new ScheduledJobsBackfillMigration(
          logger as any, makeKvStore('true') as any, makeScheduler() as any, makeAppConfig(), noBackoff,
        ).run({ ignoreDoneFlag: true });

        const lines = omittedLine(logger);
        expect(lines).to.have.length(1);
        expect(lines[0]?.args[0]).to.not.contain('completion flag');
        expect(lines[0]?.args[1]).to.deep.equal({ page: 1, failed_orgs: 0 });
        expect(result.errored).to.equal(1);
      });

      it('counts the orgs the connector service could not read, without naming them', async () => {
        const logger = makeLogger();
        executeStub.resolves(partialPage({ failedOrgs: ['org-8', 'org-9'] }));

        await new ScheduledJobsBackfillMigration(
          logger as any, makeKvStore('true') as any, makeScheduler() as any, makeAppConfig(), noBackoff,
        ).run({ ignoreDoneFlag: true });

        const lines = omittedLine(logger);
        expect(lines).to.have.length(1);
        expect(lines[0]?.args[1]).to.deep.equal({ page: 1, failed_orgs: 2 });
        expect(JSON.stringify(lines[0]?.args)).to.not.contain('org-9');
      });

      it('still says the completion flag is not set on the migration itself', async () => {
        const logger = makeLogger();
        executeStub.resolves(partialPage({ failedOrgs: ['org-9'] }));

        await new ScheduledJobsBackfillMigration(
          logger as any, makeKvStore(null) as any, makeScheduler() as any, makeAppConfig(), noBackoff,
        ).run();

        const lines = omittedLine(logger);
        expect(lines).to.have.length(1);
        expect(lines[0]?.args[0]).to.equal(`${OMITTED}; completion flag NOT set`);
        expect(lines[0]?.args[1]).to.deep.equal({ page: 1, failed_orgs: 1 });
      });
    });

    describe('a connector whose settings could not be read after a save', () => {
      const owed = (connectorId: string) =>
        makeScheduler({
          listReconcilesPending: sinon.stub().resolves([{ connectorId, orgId: 'org-1', at: 1 }]),
          getJobStatus: sinon.stub().resolves({ id: 'old-job' }),
        });
      const byId = (item: object) => ({ statusCode: 200, data: { success: true, items: [item], hasMore: false } });
      const run = (scheduler: any) =>
        new ScheduledJobsBackfillMigration(
          makeLogger() as any, makeKvStore('true') as any, scheduler, makeAppConfig(), noBackoff,
        ).run({ ignoreDoneFlag: true });

      it('has its existing job rewritten from its own settings, asked for by id', async () => {
        const scheduler = owed('conn-1');
        executeStub.onFirstCall().resolves(okEnumerationResponse([]));
        executeStub.onSecondCall().resolves(byId(sampleScheduledItem));

        await run(scheduler);

        expect(executeStub.secondCall.args[0]).to.contain('connectorIds=conn-1');
        expect(scheduler.upsertRepeatingSchedule.calledOnce).to.equal(true);
        expect(scheduler.upsertRepeatingSchedule.firstCall.args[2].scheduleConfig.intervalMinutes).to.equal(30);
        expect(scheduler.clearReconcilePending.calledOnceWith('conn-1')).to.equal(true);
      });

      it('loses its job when its settings say sync is off', async () => {
        const scheduler = owed('conn-1');
        executeStub.onFirstCall().resolves(okEnumerationResponse([]));
        executeStub.onSecondCall().resolves(byId({ ...sampleScheduledItem, isActive: false }));

        await run(scheduler);

        expect(scheduler.removeConnectorSchedules.calledOnceWith('Confluence', 'conn-1', 'org-1')).to.equal(true);
        expect(scheduler.clearReconcilePending.calledOnce).to.equal(true);
      });

      it('keeps its job and stays owed when its settings cannot be read', async () => {
        const scheduler = owed('conn-1');
        executeStub.onFirstCall().resolves(okEnumerationResponse([]));
        executeStub.onSecondCall().resolves(byId({ connectorId: 'conn-1', unreadable: true }));

        await run(scheduler);

        expect(
          scheduler.removeConnectorSchedules.called || scheduler.removeJobsForConnector.called,
        ).to.equal(false);
        expect(scheduler.upsertRepeatingSchedule.called).to.equal(false);
        expect(scheduler.clearReconcilePending.called).to.equal(false);
      });

      it('still applies later batches when one batch cannot be read', async () => {
        const owedIds = Array.from({ length: 51 }, (_, i) => `conn-${i}`)
        const scheduler = makeScheduler({
          listReconcilesPending: sinon.stub().resolves(owedIds.map((connectorId) => ({ connectorId, orgId: 'org-1', at: 1 }))),
        });
        executeStub.onFirstCall().resolves(okEnumerationResponse([]));
        executeStub.onSecondCall().rejects(new Error('connector service busy'));
        executeStub.onThirdCall().resolves(byId({ ...sampleScheduledItem, connectorId: 'conn-50' }));

        const result = await run(scheduler);

        expect(executeStub.thirdCall.args[0]).to.contain('connectorIds=conn-50');
        expect(scheduler.upsertRepeatingSchedule.calledOnce).to.equal(true);
        expect(scheduler.clearReconcilePending.calledOnceWith('conn-50')).to.equal(true);
        expect(result.errored).to.equal(1);
      });

      it('loses its job when the connector no longer exists', async () => {
        const scheduler = owed('conn-1');
        executeStub.onFirstCall().resolves(okEnumerationResponse([]));
        executeStub.onSecondCall().resolves(byId({ connectorId: 'conn-1', missing: true }));

        await run(scheduler);

        expect(scheduler.removeJobsForConnector.calledOnceWith('conn-1', 'org-1')).to.equal(true);
      });

      it('loses its job when the connector is being deleted', async () => {
        const scheduler = owed('conn-1');
        executeStub.onFirstCall().resolves(okEnumerationResponse([]));
        executeStub.onSecondCall().resolves(byId({ ...sampleScheduledItem, connectorId: 'conn-1', deleting: true }));

        await run(scheduler);

        expect(scheduler.removeJobsForConnector.calledOnceWith('conn-1', 'org-1')).to.equal(true);
        expect(scheduler.upsertRepeatingSchedule.called).to.equal(false);
        expect(scheduler.clearReconcilePending.calledOnce).to.equal(true);
      });
    });
  });

  describe('successful schedule', () => {
    it('schedules each SCHEDULED+active connector and sets the flag', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.resolves(
        okEnumerationResponse([
          sampleScheduledItem,
          {
            ...sampleScheduledItem,
            connectorId: 'conn-2',
            type: 'GoogleDrive',
            orgId: 'org-2',
          },
        ]),
      );

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();

      expect(scheduler.scheduleJob.callCount).to.equal(2);
      // First call: Confluence / conn-1 / org-1
      const firstArgs = scheduler.scheduleJob.firstCall.args;
      expect(firstArgs[0]).to.equal('Confluence');
      expect(firstArgs[1]).to.equal('conn-1');
      expect(firstArgs[3]).to.equal('org-1');
      expect(firstArgs[4]).to.equal(sampleScheduledItem.ownerUserId);

      // Flag set after success
      expect(
        kv.set.calledOnceWith(
          configPaths.connectorSyncScheduledJobsMigrationV2,
          'true',
        ),
      ).to.equal(true);
    });
  });

  // ------------------------------------------------------------
  // Defensive per-connector skip (job already exists)
  // ------------------------------------------------------------
  describe('per-connector idempotency', () => {
    it('skips connectors that already have a job', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler({
        getJobStatus: sinon.stub().resolves({ id: 'existing-job' }),
      });
      executeStub.resolves(okEnumerationResponse([sampleScheduledItem]));

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();

      expect(scheduler.getJobStatus.calledOnce).to.equal(true);
      expect(scheduler.scheduleJob.called).to.equal(false);
      // Flag still set so we don't re-enumerate next boot
      expect(kv.set.calledOnce).to.equal(true);
    });

    it('skips items that arrive with isActive=false', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.resolves(
        okEnumerationResponse([{ ...sampleScheduledItem, isActive: false }]),
      );

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();
      expect(scheduler.scheduleJob.called).to.equal(false);
    });

    it('skips items where strategy is not SCHEDULED', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.resolves(
        okEnumerationResponse([
          {
            ...sampleScheduledItem,
            sync: { selectedStrategy: 'MANUAL' },
          },
        ]),
      );

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();
      expect(scheduler.scheduleJob.called).to.equal(false);
    });

    it('skips items where intervalMinutes is invalid', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.resolves(
        okEnumerationResponse([
          {
            ...sampleScheduledItem,
            sync: {
              selectedStrategy: 'SCHEDULED',
              scheduledConfig: { intervalMinutes: 0 },
            },
          },
        ]),
      );

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();
      expect(scheduler.scheduleJob.called).to.equal(false);
      expect(logger.warn.called).to.equal(true);
    });
  });

  // ------------------------------------------------------------
  // Per-connector errors don't abort the run
  // ------------------------------------------------------------
  describe('error isolation', () => {
    it('one failing connector does not block the others', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler({
        scheduleJob: sinon
          .stub()
          .onFirstCall()
          .rejects(new Error('redis flapping'))
          .onSecondCall()
          .resolves({ id: 'ok' }),
      });
      executeStub.resolves(
        okEnumerationResponse([
          { ...sampleScheduledItem, connectorId: 'conn-1' },
          { ...sampleScheduledItem, connectorId: 'conn-2' },
        ]),
      );

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();

      expect(scheduler.scheduleJob.callCount).to.equal(2);
      expect(logger.error.called).to.equal(true);
      // Flag NOT set when errored > 0 — migration retries on next boot for failed connectors
      expect(kv.set.called).to.equal(false);
    });
  });

  // ------------------------------------------------------------
  // Enumeration failures: do NOT set flag (so next boot retries)
  // ------------------------------------------------------------
  describe('enumeration failures', () => {
    it('does not set the flag when a page omitted connectors after a config read failure', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.resolves({
        statusCode: 200,
        data: {
          success: true,
          items: [sampleScheduledItem],
          hasMore: false,
          partial: true,
        },
      });

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();

      expect(scheduler.scheduleJob.callCount).to.equal(1);
      expect(kv.set.called).to.equal(false);
      expect(logger.warn.called).to.equal(true);
    });

    it('does not set flag when Python returns non-2xx', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.resolves({ statusCode: 500, data: { error: 'oops' } });

      // noBackoff: collapse retries to 1 attempt so the test completes instantly.
      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
        noBackoff,
      );
      await m.run();

      expect(scheduler.scheduleJob.called).to.equal(false);
      expect(kv.set.called).to.equal(false);
      expect(logger.warn.called).to.equal(true);
    });

    it('does not set flag when executeConnectorCommand throws', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.rejects(new Error('connect ECONNREFUSED'));

      // noBackoff: single attempt, no delay.
      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
        noBackoff,
      );
      await m.run();

      expect(scheduler.scheduleJob.called).to.equal(false);
      expect(kv.set.called).to.equal(false);
      expect(logger.warn.called).to.equal(true);
    });

    it('skips when connectorBackend URL is missing from AppConfig', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        { connectorBackend: '', scopedJwtSecret: 'secret' } as any,
        noBackoff,
      );
      await m.run();

      expect(executeStub.called).to.equal(false);
      expect(scheduler.scheduleJob.called).to.equal(false);
      expect(kv.set.called).to.equal(false);
    });

    it('skips when scopedJwtSecret is missing', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        { connectorBackend: 'http://x', scopedJwtSecret: '' } as any,
        noBackoff,
      );
      await m.run();

      expect(jwtStub.called).to.equal(false);
      expect(executeStub.called).to.equal(false);
    });
  });

  // ------------------------------------------------------------
  // Multi-page batch fetch
  // ------------------------------------------------------------
  describe('paginated batch fetch', () => {
    it('follows hasMore=true and fetches subsequent pages until hasMore=false', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();

      // Page 1: hasMore=true → Node fetches page 2
      // Page 2: hasMore=false → stop
      executeStub
        .onFirstCall().resolves({
          statusCode: 200,
          data: {
            success: true,
            items: [sampleScheduledItem],
            hasMore: true,
          },
        })
        .onSecondCall().resolves({
          statusCode: 200,
          data: {
            success: true,
            items: [{ ...sampleScheduledItem, connectorId: 'conn-2' }],
            hasMore: false,
          },
        });

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();

      // Two batch calls (skip=0 then skip=50)
      expect(executeStub.callCount).to.equal(2);
      // Both connectors scheduled
      expect(scheduler.scheduleJob.callCount).to.equal(2);
      expect(kv.set.calledOnce).to.equal(true);
    });
  });

  // ------------------------------------------------------------
  // Auth header construction
  // ------------------------------------------------------------
  describe('auth header', () => {
    it('mints scoped JWT with system identifiers and a Bearer header', async () => {
      const logger = makeLogger();
      const kv = makeKvStore(null);
      const scheduler = makeScheduler();
      executeStub.resolves(okEnumerationResponse([]));

      const m = new ScheduledJobsBackfillMigration(
        logger as any,
        kv as any,
        scheduler as any,
        makeAppConfig(),
      );
      await m.run();

      expect(jwtStub.calledOnce).to.equal(true);
      expect(jwtStub.firstCall.args[0]).to.equal('system');
      expect(jwtStub.firstCall.args[1]).to.equal('system');
      expect(jwtStub.firstCall.args[2]).to.equal('secret');

      const [, , headers] = executeStub.firstCall.args;
      expect(headers.Authorization).to.equal('Bearer signed.jwt.token');
      expect(headers).to.not.have.property('X-Is-Admin');
    });
  });
});
