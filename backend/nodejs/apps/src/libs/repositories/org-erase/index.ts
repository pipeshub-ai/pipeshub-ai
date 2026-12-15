import { docStore } from '../store-select';
import { MongoOrgEraseRepository } from './mongo';
import { PgOrgEraseRepository } from './pg';
import type { OrgEraseRepository } from './types';

export * from './types';

let repo: OrgEraseRepository | null | undefined;

/** The selected store's; null when an edition installed none (the org purge then does not run). */
export const getOrgEraseRepository = (): OrgEraseRepository | null =>
  repo === undefined
    ? (repo =
        docStore() === 'postgres'
          ? new PgOrgEraseRepository()
          : new MongoOrgEraseRepository())
    : repo;

/** Replaces the repository (tests); no argument restores the default for the selected store. */
export const setOrgEraseRepository = (r?: OrgEraseRepository | null): void => {
  repo = r;
};
