import { getDashboardSharing } from '../../libs/edition/dashboard-sharing';
import type {
  DashboardPerson,
  SharePrincipal,
} from '../../libs/repositories/dashboard';

/** Everything a dashboard can be shared with that stands for one person. */
export interface PrincipalResolver {
  /** Read again for each decision, never kept: somebody who has left a circle of readers is no reader from then on. */
  principalsOf(person: DashboardPerson): Promise<readonly SharePrincipal[]>;
}

const themselves: PrincipalResolver = {
  principalsOf: ({ userId }) => Promise.resolve([{ type: 'user', id: userId }]),
};

let resolver = themselves;

/** For a build where a dashboard can be shared with more than single people; no argument restores the default. */
export const setPrincipalResolver = (
  r: PrincipalResolver = themselves,
): void => {
  resolver = r;
};

/** None while dashboards cannot be shared here: then the person has their own only. */
export const principalsOf = async (
  person: DashboardPerson,
): Promise<readonly SharePrincipal[]> =>
  (await getDashboardSharing().available())
    ? resolver.principalsOf(person)
    : [];
