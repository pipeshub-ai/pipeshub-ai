/**
 * Project repository: workspaces that group chats under shared instructions,
 * a knowledge scope and members. Rows leave as plain objects with string ids.
 * Who may see or change a project is the service's decision (it computes the
 * caller's role); the repository stores and finds.
 */
import type {
  IProjectAppliedFilters,
  IProjectKnowledgeScope,
  ProjectChatSharing,
  ProjectDto,
  ProjectMemberRole,
  ProjectPrincipalType,
  ProjectVisibility,
} from '../../../modules/projects/types/project.interfaces';
import type { Tx } from '../uow';

export type { ProjectDto, ProjectMemberRole };

export interface NewProject {
  name: string;
  description?: string;
  icon?: string;
  color?: string;
  instructions?: string;
  knowledgeScope?: IProjectKnowledgeScope;
  appliedFilters?: IProjectAppliedFilters;
  tools: string[];
}

/** Fields a write may change; a key present with `undefined` clears the stored value. */
export interface ProjectPatch {
  name?: string;
  description?: string;
  icon?: string;
  color?: string;
  instructions?: string;
  knowledgeScope?: IProjectKnowledgeScope;
  appliedFilters?: IProjectAppliedFilters;
  tools?: string[];
  visibility?: ProjectVisibility;
  chatSharing?: ProjectChatSharing;
  isArchived?: boolean;
  archivedBy?: string;
}

export interface ProjectListQuery {
  scope: 'mine' | 'shared' | 'all';
  includeArchived: boolean;
  isArchived?: boolean;
  search?: string;
  /** Graph ids of the teams the caller belongs to. */
  teamIds: string[];
  skip: number;
  limit: number;
}

export interface ProjectMemberInput {
  principalId: string;
  principalType: ProjectPrincipalType;
  role: ProjectMemberRole;
}

export interface ProjectRepository {
  /** The project if it is not deleted (any organisation: the caller checks the role). */
  getLive(id: string): Promise<ProjectDto | null>;
  /** The project if it is deleted. */
  getDeleted(id: string): Promise<ProjectDto | null>;
  create(orgId: string, userId: string, input: NewProject): Promise<ProjectDto>;
  /**
   * The caller's pinned projects first (their own pin; a legacy project-wide
   * pin counts only for the owner), then most recent activity; `total`
   * ignores the page.
   */
  list(
    orgId: string,
    userId: string,
    q: ProjectListQuery,
  ): Promise<{ rows: ProjectDto[]; total: number }>;
  /**
   * Writes the patch on the live project; null when there is none. With `expected`, only while each field in it still
   * holds what the caller read, and a ConflictError otherwise: of two saves that read the same lists, one is told.
   * `bumpAcl` moves the access version (`bumpAclVersion`) in the same write, so neither is stored without the other; a
   * store that keeps none (`refusesAclVersions`) is not asked for it.
   */
  update(
    id: string,
    patch: ProjectPatch,
    expected?: ProjectPatch,
    bumpAcl?: boolean,
  ): Promise<ProjectDto | null>;
  /**
   * Pins or unpins the project in one person's own list; atomic, so two people
   * pinning at once both stick. Unpinning as the owner also clears the legacy
   * project-wide pin (`clearLegacyPin`). Null when there is no live project.
   */
  setPinned(
    id: string,
    userId: string,
    pinned: boolean,
    clearLegacyPin: boolean,
  ): Promise<ProjectDto | null>;
  /** Marks the live project deleted; null when there is none. */
  markDeleted(
    id: string,
    deletedBy: string,
    tx?: Tx,
  ): Promise<ProjectDto | null>;
  /**
   * Ids of the organisation's deleted projects deleted at or before `deletedBefore` (and at or after `deletedSince`
   * when given), in id order after `afterId`, by the delete time `markDeleted` recorded. A project deleted before that
   * was recorded is never listed until `dateUndatedDeletes` dates it.
   */
  listPurgeable(
    orgId: string,
    deletedBefore: Date,
    deletedSince: Date | null,
    limit: number,
    afterId?: string,
  ): Promise<string[]>;
  /** Gives the organisation's deleted projects that have no delete time the time `at`; how many it dated. */
  dateUndatedDeletes(orgId: string, at: Date): Promise<number>;
  /** Removes a deleted project of the organisation with its members; false when there is none. */
  purge(orgId: string, id: string): Promise<boolean>;
  /**
   * Adds the members, or changes the role of those already listed. The owner is
   * implicit and never stored as a member. Null when there is no live project.
   * `onlyNew` leaves those already listed as they are. With `ownerUserId`, only while that person owns the project.
   */
  upsertMembers(
    id: string,
    members: ProjectMemberInput[],
    addedBy: string,
    opts?: { onlyNew?: boolean; ownerUserId?: string; tx?: Tx },
  ): Promise<ProjectDto | null>;
  removeMember(
    id: string,
    principalId: string,
    principalType: ProjectPrincipalType,
  ): Promise<ProjectDto | null>;
  /** Live projects of this organisation, or those of them in `onlyIds`, that have a linked collection, by id. */
  listWithLinkedKb(orgId: string, onlyIds?: string[]): Promise<ProjectDto[]>;
  /** Live projects of this organisation that list the person as a member and have a linked collection. */
  listWithLinkedKbForMember(
    orgId: string,
    userId: string,
  ): Promise<ProjectDto[]>;
  /**
   * Removes the person from every project's members in the organisation; returns the ids of the projects that listed them.
   * `onRemoved` hears each project once its removal committed, also when a later one then fails.
   */
  removeUserFromAll(
    orgId: string,
    userId: string,
    onRemoved?: (projectId: string) => void,
    tx?: Tx,
  ): Promise<string[]>;
  /**
   * Moves the access version of the projects, which cached access decisions are keyed on. Only an access policy that keeps
   * access versions calls it.
   */
  bumpAclVersion(orgId: string, ids: string[]): Promise<void>;
  /** Set where the store keeps no access versions: `bumpAclVersion` always refuses, so a change that needs it is refused first. */
  readonly refusesAclVersions?: true;
  /**
   * Makes `toUserId` the owner of every live project `fromUserId` owns (dropping their own member row), or of those of
   * them in `onlyIds`; returns the ids. No write starts once `signal` has aborted (it rejects with its reason then).
   * In `tx` when given. `onMemberDropped` gets each member row of the new owner that the move itself removed.
   */
  transferOwner(
    orgId: string,
    fromUserId: string,
    toUserId: string,
    onlyIds?: string[],
    signal?: AbortSignal,
    tx?: Tx,
    onMemberDropped?: (projectId: string, role: ProjectMemberRole) => void,
  ): Promise<string[]>;
  /**
   * Ids of live projects the person owns, belongs to (directly or through one of
   * `teamIds`), or can see because they are organisation-wide.
   */
  listAccessibleIds(
    orgId: string,
    userId: string,
    teamIds: string[],
  ): Promise<string[]>;
  /** Whether some live project of the organisation has a team among its members. */
  orgHasTeamMembers(orgId: string): Promise<boolean>;
  /** Whether the project is live and has no team among its members. */
  isLiveWithoutTeamMembers(id: string): Promise<boolean>;
  /** Sets the activity time to now. */
  touchActivity(id: string): Promise<void>;
  /**
   * Links a collection only while the project still holds `previousKbId`
   * (null for none) and, with `sharedAs`, is live and shared as in that read;
   * null when another caller linked one first or the sharing changed.
   */
  claimLinkedKb(
    id: string,
    previousKbId: string | null,
    kbId: string,
    sharedAs?: ProjectDto,
  ): Promise<ProjectDto | null>;
  /**
   * Whether the project's file collection may give more than the project does (`project-access-mark.ts`): null when it was
   * never checked, '' when it was and nothing was given since. Undefined when there is no live project. Kept apart from
   * `ProjectDto`, so no answer carries it.
   */
  accessMark(id: string): Promise<string | null | undefined>;
  /** Stores another mark while the live project still holds `from`; false otherwise. Changes nothing else of the project. */
  moveAccessMark(id: string, from: string | null, to: string): Promise<boolean>;
  /**
   * Live projects with a collection to check, in id order after `afterId`: those never checked, or those with a mark, but
   * for `wait:<time in ms>:…` with a time to come.
   */
  listAccessToCheck(
    orgId: string,
    neverChecked: boolean,
    limit: number,
    afterId?: string,
  ): Promise<Array<{ projectId: string; mark: string | null }>>;
}
