/**
 * The store pieces a build may replace at start-up, as the store suites install them, so the suites test what the build
 * runs: the org erase repository of a document store and the organisation walk on PostgreSQL. A build that replaces them
 * replaces this one file.
 */
import { getOrgEraseRepository, setOrgEraseRepository, type OrgEraseRepository } from '../../src/libs/repositories/org-erase';
import { PgIdentityPort } from '../../src/libs/repositories/identity/pg';

/** The org erase repository for this document store, as the application's factory gives it. */
export function editionOrgEraseRepository(docStore: 'mongo' | 'postgres'): OrgEraseRepository | null {
  const was = process.env.DOC_STORE;
  process.env.DOC_STORE = docStore;
  try {
    setOrgEraseRepository();
    return getOrgEraseRepository();
  } finally {
    if (was === undefined) delete process.env.DOC_STORE;
    else process.env.DOC_STORE = was;
    setOrgEraseRepository();
  }
}

/** The identity port whose `nextOrgId` walks the organisations on PostgreSQL. */
export const EditionPgIdentityPort = PgIdentityPort;
