import sinon from 'sinon'
import * as scheduledConnectorsClient from '../../src/modules/crawling_manager/utils/scheduled_connectors_client'
import type { CrawlingSchedulerService } from '../../src/modules/crawling_manager/services/crawling_service'

/**
 * Saving or toggling a connector repairs its crawl schedule in the background. While the connector's settings cannot be
 * read, the repair reads them again after 5 and 30 seconds: with no settings to read, that is inside whatever test runs
 * by then, which sees a call it did not make. This answers the first read, so the repair ends with the test that started
 * it. `sinon.restore()` takes the answer away; await `scheduleRepairsRead()` before it. Give the handler a scheduler too,
 * `idleScheduler()` for one: the repair tries a scheduler that fails, or is missing, again after 200 ms and a second.
 */
export const answerScheduleRepairs = (orgId: string): void => {
  sinon
    .stub(scheduledConnectorsClient, 'fetchScheduledConnectorsPage')
    .callsFake(async (_config, _page, connectorIds = []) => ({
      items: connectorIds.map((connectorId) => ({
        connectorId,
        orgId,
        type: 'Drive',
        isActive: false,
        ownerUserId: 'owner-1',
        sync: {},
      })),
      hasMore: false,
      partial: false,
      failedOrgs: 0,
    }))
}

/** A scheduler with nothing to remove for the inactive connector above, so a repair ends at once. */
export const idleScheduler = (): CrawlingSchedulerService =>
  ({
    removeConnectorSchedules: sinon.stub().resolves(false),
    markReconcilePending: sinon.stub().resolves(),
    clearReconcilePending: sinon.stub().resolves(),
  }) as unknown as CrawlingSchedulerService

/** The repairs of the requests answered so far are done: they start in the event loop's next turn. */
export const scheduleRepairsRead = (): Promise<void> => new Promise((resolve) => setImmediate(resolve))
