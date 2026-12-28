import type { DashboardRepository } from '../../src/libs/repositories/dashboard'

/** The dashboards of an install where nobody has one, for tests of accounts that come and go: `setDashboardRepository(noDashboards())`. */
export const noDashboards = (own: Partial<DashboardRepository> = {}): DashboardRepository =>
  ({
    list: async () => ({ rows: [], total: 0 }),
    readersOf: async () => [],
    handOver: async () => 0,
    giveBack: async () => 0,
    forgetPerson: async () => 0,
    erasePerson: async () => 0,
    ...own,
  }) as DashboardRepository
