import { getDashboardRepository } from '../../../libs/repositories/dashboard';
import { isValidId } from '../../../libs/repositories/ids';
import { principalsOf } from '../../dashboards/principals';
import { sourceFailed } from './failed';
import type { PinnedItemSource } from './source';

export const dashboardsSource: PinnedItemSource = {
  kind: 'dashboard',

  // As the store writes it: another spelling of the same id would be a second pin of one dashboard.
  isId: (id) => isValidId(id) && id === id.toLowerCase(),

  async look(_req, person, ids) {
    try {
      const open = await getDashboardRepository().findOpenableSummaries(
        { ...person, principals: await principalsOf(person) },
        ids,
      );
      return new Map(open.map(({ _id, title }) => [_id, { title }]));
    } catch (error) {
      sourceFailed('dashboard', error);
      return null;
    }
  },
};
