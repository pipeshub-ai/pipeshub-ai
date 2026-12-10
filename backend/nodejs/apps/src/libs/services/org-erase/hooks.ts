/**
 * What an edition changes in the erase of a deleted organisation (`OrgEraser`) and in its deactivation at delete
 * (`OrgLifecycleService`). Installed once at boot; this build's defaults erase everything of the organisation but its
 * record, which stays as a tombstone with its contact details removed.
 */
import type {
  OrgEraseTrack,
  TombstoneField,
} from '../../repositories/org-erase/types';

/** `deleted`: an organisation an admin deleted. `selected`: an edition's own selection of organisations to erase. */
export type OrgEraseMode = OrgEraseTrack;

export interface OrgEraseHooks {
  /**
   * Document kinds kept when the organisation is erased, as the store names them: MongoDB model names, PostgreSQL
   * `schema.table` (a name the PostgreSQL erase does not know stops it).
   */
  retainedKinds(mode: OrgEraseMode): ReadonlySet<string>;
  /**
   * Removes every stored file of the organisation and answers how many are left (0 or more). Runs once the connectors
   * service has answered done, which is after its guard passed; it throws when the storage refuses the delete.
   */
  deleteOrgFiles(orgId: string): Promise<number>;
  /** Redis keys of the organisation an edition writes: exact keys and scan patterns. */
  redisPatterns(orgId: string): { exact: string[]; scan: string[] };
  /** Documents of the organisation not keyed by its id; gets its accounts' emails, read before they are removed. */
  extraDocs(orgId: string, emails: string[], mode: OrgEraseMode): Promise<void>;
  /** Extra counts for the final check; a non-zero count keeps the erase open. */
  extraResidual(orgId: string): Promise<Record<string, number>>;
  /** Runs at delete, after schedules and access are gone. */
  onDeactivate(orgId: string): Promise<void>;
  /** Contact details removed from the tombstone once the erase is done. */
  scrubTombstone(mode: OrgEraseMode): TombstoneField[];
  /** Keys (suffixes) the final check ignores because the erase still needs them; removed by `afterErased`. */
  keptKeys(orgId: string): string[];
  /** Runs once the final check passed. */
  afterErased(orgId: string): Promise<void>;
}

/** Contact details a deleted organisation's tombstone does not keep. */
export const TOMBSTONE_CONTACT_FIELDS: readonly TombstoneField[] = [
  'contactEmail',
  'phoneNumber',
  'permanentAddress',
];

/** `deleteOrgFiles` must be supplied: the default has no storage. */
export const defaultOrgEraseHooks = (
  deleteOrgFiles: (orgId: string) => Promise<number>,
): OrgEraseHooks => ({
  retainedKinds: () => new Set<string>(),
  deleteOrgFiles,
  redisPatterns: () => ({ exact: [], scan: [] }),
  extraDocs: async () => {},
  extraResidual: () => Promise.resolve({}),
  onDeactivate: async () => {},
  scrubTombstone: () => [...TOMBSTONE_CONTACT_FIELDS],
  keptKeys: () => [],
  afterErased: async () => {},
});

let installed: OrgEraseHooks | null = null;

/** Called at boot: first with this build's defaults, then by an edition that replaces them. */
export const installOrgEraseHooks = (hooks: OrgEraseHooks | null): void => {
  installed = hooks;
};

export const orgEraseHooksInstalled = (): boolean => installed !== null;

/** Throws before boot installed them: an erase must not run without knowing how to remove files. */
export const orgEraseHooks = (): OrgEraseHooks => {
  if (!installed) throw new Error('the org erase hooks are not installed');
  return installed;
};
