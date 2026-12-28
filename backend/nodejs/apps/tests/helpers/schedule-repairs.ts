import sinon from 'sinon'
import * as scheduledConnectorsClient from '../../src/modules/crawling_manager/utils/scheduled_connectors_client'

/**
 * Saving or toggling a connector repairs its crawl schedule in the background. While the connector's settings cannot be
 * read, the repair reads them again after 5 and 30 seconds: with no settings to read, that is inside whatever test runs
 * by then, which sees a call it did not make. This answers the first read, so the repair ends with the test that started
 * it. `sinon.restore()` takes the answer away; await `scheduleRepairsRead()` before it.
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

/** The repairs of the requests answered so far have made their first read: they start in the event loop's next turn. */
export const scheduleRepairsRead = (): Promise<void> => new Promise((resolve) => setImmediate(resolve))
