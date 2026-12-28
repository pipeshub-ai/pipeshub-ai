/**
 * Org repository: the organisation record, its logo, and the one use case that
 * creates an organisation together with its first administrator.
 *
 * Rows leave as plain objects with string ids. "Live" means not removed.
 */
import type { Address } from '../../utils/address.utils';
import type { Tx } from '../uow';

export type AccountType = 'individual' | 'business';
export type OnboardingStatus = 'configured' | 'notConfigured' | 'skipped';

export interface OrgDto {
  _id: string;
  slug?: string;
  registeredName?: string;
  shortName?: string;
  domain: string;
  contactEmail: string;
  accountType: AccountType;
  phoneNumber?: string;
  permanentAddress?: Address;
  onBoardingStatus?: string;
  isDeleted: boolean;
  deletedByUser?: string;
  /** When it was deleted (stores that keep it); the erase after the grace window counts from here. */
  deletedAt?: Date;
  adminRoleGuardAt?: Date;
  createdAt?: Date;
  updatedAt?: Date;
  __v?: number;
}

/** Fields the organisation's admin may change. */
export type OrgPatch = Partial<
  Pick<OrgDto, 'contactEmail' | 'registeredName' | 'shortName'>
> & { permanentAddress?: string };

export interface OrgLogoDto {
  _id: string;
  orgId?: string;
  logo?: string | null;
  logoUrl?: string | null;
  mimeType?: string | null;
}

/** The ids of an organisation and its first administrator, chosen before the creation unit starts (it runs as that organisation). */
export interface NewOrgIds {
  orgId: string;
  adminUserId: string;
}

export interface NewOrgWithAdmin {
  /** From `allocateIds`. */
  ids: NewOrgIds;
  /** Organisation fields as the caller supplied them, plus the derived domain and onboarding status. */
  org: Record<string, unknown>;
  /**
   * The organisation's slug; omitted or empty, the store assigns the next `org-<n>`. Lower-case words joined by hyphens, at most
   * 64 characters, not `org-<digits>`; one that is malformed or already taken fails with the same `ValidationError`.
   */
  slug?: string;
  admin: { fullName: string; email: string };
  passwordHash: string;
  ipAddress: string | undefined;
  /**
   * Refuse (`BadRequestError`) when the install has a live organisation already. Creations that ask for it are checked one after
   * another, so of several at the same moment at most one succeeds. Without a transaction (MongoDB on a single server) they may
   * all be refused.
   */
  onlyOrg?: boolean;
}

export interface OrgRepository {
  /** Every organisation record, removed and erased ones (tombstones) included. */
  count(): Promise<number>;
  /** The organisations that are not removed; an erased one is a removed tombstone. */
  countLive(): Promise<number>;
  getLive(orgId: string): Promise<OrgDto | null>;
  /** Whether the organisation exists and is not removed (a row without the flag counts as live). */
  isActive(orgId: string): Promise<boolean>;
  /** The first live organisation (single-organisation deployments). */
  getFirstLive(opts?: { hydrate?: boolean }): Promise<OrgDto | null>;
  /** How many organisations are live (a store may stop counting at 2) and the oldest: the single-organisation answer is `count === 1`. */
  liveSummary(): Promise<{ count: number; oldestId: string | null }>;
  /** Fresh ids for `createWithAdmin`; the caller binds the new organisation's context with them before it opens its unit of work. */
  allocateIds(): NewOrgIds;
  getAccountType(orgId: string): Promise<Pick<OrgDto, 'accountType'> | null>;
  /** The organisation's display names (consent pages). */
  getNames(
    orgId: string,
  ): Promise<Pick<OrgDto, 'registeredName' | 'shortName'> | null>;
  getOnboardingStatus(
    orgId: string,
  ): Promise<Pick<OrgDto, 'onBoardingStatus'> | null>;
  /** Writes the given fields; null when there is no organisation with this id. */
  update(orgId: string, patch: OrgPatch): Promise<OrgDto | null>;
  /** Null when the organisation is not live. */
  setOnboardingStatus(orgId: string, status: string): Promise<OrgDto | null>;
  /** Remembers that the organisation has, or once had, a custom source; never taken back. */
  noteCustomSource(orgId: string): Promise<void>;
  /** After a restore from a backup: a stored no is not known any more, a yes stays. */
  forgetNoCustomSource(orgId: string): Promise<void>;
  /**
   * False only from the organisation's creation or from the migration that adds the column. Null: not known (it lived in a store
   * without the mark, or the store was restored from a backup), so the caller has to ask the graph. Nothing may turn it into false.
   */
  hadCustomSource(orgId: string): Promise<boolean | null>;
  /** Marks the live organisation removed, and when and by whom where the store keeps it; null when it is not live. */
  softDelete(
    orgId: string,
    opts?: { deletedByUser?: string },
  ): Promise<OrgDto | null>;
  /**
   * Creates the organisation, its administrator (with a password), the
   * "everyone" and "standard" groups and the default sign-in configuration.
   * The slug is `input.slug`, else assigned when the organisation row is written, last. Pass the
   * `tx` of a unit of work to make the writes atomic where the store can.
   */
  createWithAdmin(
    input: NewOrgWithAdmin,
    tx?: Tx,
  ): Promise<{
    org: OrgDto;
    adminUserId: string;
    adminEmail: string;
  }>;

  getLogo(orgId: string): Promise<OrgLogoDto | null>;
  setLogo(orgId: string, logo: string, mimeType: string): Promise<void>;
  /** Empties the logo but keeps the row; null when the organisation never had one. */
  removeLogo(orgId: string): Promise<OrgLogoDto | null>;
}
