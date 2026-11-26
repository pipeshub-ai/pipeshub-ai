/**
 * What an edition changes in the erase of a deleted organisation (`OrgEraser`) and in its deactivation at delete
 * (`OrgLifecycleService`). Installed once at boot; this build's defaults erase everything of the organisation but its
 * record, which stays as a tombstone with its contact details removed.
 */
import type { OrgEraseRow } from '../../repositories/org-erase/types';

/** `deleted`: an organisation an admin deleted. `selected`: an edition's own selection of organisations to erase. */
export type OrgEraseMode = 'deleted' | 'selected';

export interface OrgEraseHooks {
  /** Narrows which deleted organisations the purge task selects (a filter on the organisation record). */
  eligible(): Record<string, unknown>;
  /** Document kinds (model names) kept when the organisation is erased. */
  retainedKinds(mode: OrgEraseMode): ReadonlySet<string>;
  /** Removes every stored file of the organisation; runs before the erase request and again when it is done. */
  deleteOrgFiles(orgId: string): Promise<void>;
  /** Redis keys of the organisation an edition writes: exact keys and scan patterns. */
  redisPatterns(orgId: string): { exact: string[]; scan: string[] };
  /** Documents of the organisation not keyed by its id; gets its accounts' emails, read before they are removed. */
  extraDocs(orgId: string, emails: string[], mode: OrgEraseMode): Promise<void>;
  /** Extra counts for the final check; a non-zero count keeps the erase open. */
  extraResidual(orgId: string): Promise<Record<string, number>>;
  /** Runs at delete, after schedules and access are gone. */
  onDeactivate(orgId: string): Promise<void>;
  /** Record paths removed from the tombstone once the erase is done. */
  scrubTombstone(mode: OrgEraseMode): string[];
  /** Keys (suffixes) the final check ignores because the erase still needs them; removed by `afterErased`. */
  keptKeys(orgId: string): string[];
  /** Runs once the final check passed. */
  afterErased(orgId: string): Promise<void>;
}

/** Contact details a deleted organisation's tombstone does not keep. */
export const TOMBSTONE_CONTACT_FIELDS = [
  'contactEmail',
  'phoneNumber',
  'permanentAddress',
];

/** `deleteOrgFiles` must be supplied: the default has no storage. */
export const defaultOrgEraseHooks = (
  deleteOrgFiles: (orgId: string) => Promise<void>,
): OrgEraseHooks => ({
  eligible: () => ({}),
  retainedKinds: () => new Set<string>(),
  deleteOrgFiles,
  redisPatterns: () => ({ exact: [], scan: [] }),
  extraDocs: async () => {},
  extraResidual: async () => ({}),
  onDeactivate: async () => {},
  scrubTombstone: () => [...TOMBSTONE_CONTACT_FIELDS],
  keptKeys: () => [],
  afterErased: async () => {},
});

/** Reads a dotted path of a stored record. */
export const pathOf = (row: OrgEraseRow, path: string): unknown =>
  path
    .split('.')
    .reduce<unknown>(
      (v, k) =>
        v !== null && typeof v === 'object'
          ? (v as Record<string, unknown>)[k]
          : undefined,
      row,
    );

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
