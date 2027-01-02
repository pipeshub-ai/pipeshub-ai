/**
 * Dashboard repository: what a person saved to look at again. A dashboard is a definition (contracts/dashboards), never
 * its results.
 *
 * Whose dashboard it is belongs to every query, never to a check made before it. A dashboard of somebody else, one of another
 * organisation, one that does not exist and an id that is no id all give the same answer.
 */
import type { DashboardDefinition } from '../../../modules/dashboards/contract/reader';
import type { Tx } from '../uow';

/** Old versions kept beside the current one; the oldest goes first. */
export const KEPT_VERSIONS = 50;
export const MAX_SHARES = 100;
/**
 * That one person can make. What they are handed over comes on top without a limit, and counts when they make another. A bound on
 * size, not a promise: on MongoDB the count and the places are two reads, so a delete beside two creates can leave one more.
 */
export const MAX_DASHBOARDS = 200;
/**
 * How many dashboards one unit of work moves or erases. One can hold 3 MB with its earlier versions, and an admin is the heir of
 * everybody who leaves: all of theirs at once would take the store more memory and time than it has.
 */
export const STEP_SIZE = 20;
/** Of several creates at once one gets each place, and the others look again. */
export const CREATE_TRIES = MAX_DASHBOARDS;
export const NO_PLACE_FOUND =
  'other creates of the same person kept taking the place of this one';
/** Hand-overs a dashboard remembers. Past that the oldest entry goes, and that person can no longer get it back. */
export const KEPT_HAND_OVERS = 10;

/** A person in their organisation, as the session names them; never ids a client sent. */
export interface DashboardPerson {
  orgId: string;
  userId: string;
}

/** Who a dashboard is shared with. A typed pair, so another kind of principal needs no other column. */
export interface SharePrincipal {
  type: 'user';
  id: string;
}

export interface DashboardShareDto {
  principal: SharePrincipal;
  /** Null once that person was erased. */
  sharedBy: string | null;
  sharedAt: Date;
}

export interface DashboardDto {
  _id: string;
  orgId: string;
  ownerUserId: string;
  /** Goes up by one with every save. */
  version: number;
  /** Goes up with every change of who it is shared with. */
  shareRevision: number;
  /** Null when this version of the application cannot read what is stored (`readStored` refused the whole). */
  definition: DashboardDefinition | null;
  shares: DashboardShareDto[];
  /** Who wrote the current version; null once that person was erased. */
  savedBy: string | null;
  savedAt: Date;
  createdAt: Date;
}

export interface DashboardSummary {
  _id: string;
  title: string;
  version: number;
  /** People besides the owner it is shared with. */
  readers: number;
  savedAt: Date;
  createdAt: Date;
}

export interface VersionSummary {
  version: number;
  title: string;
  savedBy: string | null;
  savedAt: Date;
}

/** What a create gives: `repeated` when the key had made this one before, and nothing was made now. */
export type MadeDashboard = DashboardDto & { repeated?: true };

export interface NewDashboard {
  owner: DashboardPerson;
  /** As `checkStored` takes it, but for the tile ids: a new dashboard has given out none, so no tile may name one. */
  definition: unknown;
  /**
   * The same key from the same person makes one dashboard. A key names nothing for anybody else: the same key from another
   * person makes their own. It ends when the dashboard is deleted or handed over.
   */
  repeatKey?: string;
}

/** What the caller saw; a dashboard that is no longer there has changed meanwhile. */
export interface ExpectedState {
  version: number;
  shareRevision: number;
}

export interface ShareChange {
  add?: SharePrincipal[];
  remove?: SharePrincipal[];
}

/** Which dashboards a hand-over moves. The caller knows who is still there: a reader who has left keeps none alive. */
export type HandedOver = 'all' | { readBy: readonly string[] };

export interface DashboardRepository {
  /**
   * `key-reused`: the person used this key for another definition. The same definition again gives the dashboard made the
   * first time, as it is now. `too-many`: the person has `MAX_DASHBOARDS`. Throws `DefinitionRefused`.
   */
  create(
    input: NewDashboard,
  ): Promise<MadeDashboard | 'key-reused' | 'too-many'>;

  /** The viewer's own, last saved first, and the count of all of them; `search`: only those with this text in the title. */
  list(
    viewer: DashboardPerson,
    query: { skip: number; limit: number; search?: string },
  ): Promise<{ rows: DashboardSummary[]; total: number }>;

  /** Knows owners only: whom a dashboard is shared with cannot open it yet. */
  findOpenable(
    viewer: DashboardPerson,
    id: string,
  ): Promise<DashboardDto | null>;

  /** Those of `ids` that `findOpenable` would open, in no order. */
  findOpenableSummaries(
    viewer: DashboardPerson,
    ids: readonly string[],
  ): Promise<DashboardSummary[]>;

  /**
   * The next version. A tile without an id gets the next free one; an id this dashboard never gave out is refused
   * (`DefinitionRefused`), and none is given out twice. Null: this person has no such dashboard.
   */
  saveVersion(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    definition: unknown,
  ): Promise<DashboardDto | 'conflict' | null>;

  /**
   * Who is there already keeps who shared it with them and when. The caller checks that each person added is a live member of
   * the organisation. `too-many`: more than `MAX_SHARES` after the change.
   */
  setShares(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    change: ShareChange,
  ): Promise<DashboardDto | 'conflict' | 'too-many' | null>;

  /**
   * For an administrator, whose role the caller checks: takes every reader off, whoever owns the dashboard, and raises the
   * share revision. Returns the owner, to tell them; null when there is no such dashboard or nobody reads it.
   */
  unshareAll(
    orgId: string,
    id: string,
  ): Promise<{ ownerUserId: string } | null>;

  /** The current version first. Empty when this person has no such dashboard. */
  history(owner: DashboardPerson, id: string): Promise<VersionSummary[]>;

  /** One version, to restore it by a save. Null when it is not kept, not theirs or not readable any more. */
  findVersion(
    owner: DashboardPerson,
    id: string,
    version: number,
  ): Promise<DashboardDefinition | null>;

  /** False when this person has no such dashboard. */
  remove(owner: DashboardPerson, id: string): Promise<boolean>;

  /** Everybody the dashboards of this person are shared with, each once, themselves left out. */
  readersOf(orgId: string, userId: string): Promise<string[]>;

  /**
   * The dashboards of `from` become the heir's (`readBy`: only those that one of these people, besides `from`, reads), with their
   * readers and without earlier versions, and remember that `from` had them. One step of at most `STEP_SIZE`: the number moved,
   * and 0 only when none is left, so the caller asks until then, each time in a unit of its own. Can stop after any step.
   */
  handOver(
    orgId: string,
    from: string,
    heir: string,
    which: HandedOver,
    tx?: Tx,
  ): Promise<number>;

  /**
   * Every dashboard that remembers a hand-over by `to` is theirs again, whoever has it by now, as it is by now and without
   * earlier versions. It forgets that hand-over and all later ones. One step, as `handOver`.
   */
  giveBack(orgId: string, to: string, tx?: Tx): Promise<number>;

  /**
   * Takes the person's id out of every dashboard of the organisation: as author, reader, the one who shared it, or an earlier
   * owner, but not as the owner. So nothing can be given back to them any more. Raises the share revision of those, so that a
   * change of readers under way is refused instead of writing the person back. Takes all its steps itself, each in a unit of its
   * own, and can run again after it was cut between two: no step starts once `signal` has aborted. The number changed.
   */
  forgetPerson(
    orgId: string,
    userId: string,
    signal?: AbortSignal,
  ): Promise<number>;

  /** Deletes what the person still owns, in steps too, and then `forgetPerson`. The number of dashboards deleted or changed. */
  erasePerson(
    orgId: string,
    userId: string,
    signal?: AbortSignal,
  ): Promise<number>;
}
