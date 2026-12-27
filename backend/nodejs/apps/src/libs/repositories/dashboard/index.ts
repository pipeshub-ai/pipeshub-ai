import { MongoDashboardRepository } from './mongo';
import { PgDashboardRepository } from './pg';
import { pickStore } from '../store-select';
import type { DashboardRepository } from './types';

export * from './types';

let current: DashboardRepository | undefined;

export const getDashboardRepository = (): DashboardRepository =>
  (current ??= pickStore<DashboardRepository>('dashboard', {
    postgres: () => new PgDashboardRepository(),
    mongo: () => new MongoDashboardRepository(),
  }));

/** Replaces the repository (tests); no argument restores the default for the selected store. */
export const setDashboardRepository = (r?: DashboardRepository): void => {
  current = r;
};
