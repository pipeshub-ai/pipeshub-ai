import { docStore } from '../store-select';
import { MongoOrgEraseRepository } from './mongo';
import type { OrgEraseRepository } from './types';

export * from './types';

let repo: OrgEraseRepository | null | undefined;

/** Null where the document store has none (PostgreSQL): the org purge does not run there. */
export const getOrgEraseRepository = (): OrgEraseRepository | null =>
  repo === undefined
    ? (repo = docStore() === 'mongo' ? new MongoOrgEraseRepository() : null)
    : repo;

/** Replaces the repository (tests); no argument restores the default for the selected store. */
export const setOrgEraseRepository = (r?: OrgEraseRepository | null): void => {
  repo = r;
};
