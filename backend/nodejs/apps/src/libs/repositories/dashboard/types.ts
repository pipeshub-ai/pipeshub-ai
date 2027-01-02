/**
 * Dashboard repository: what a person saved to look at again. A dashboard is a definition (contracts/dashboards), never
 * its results.
 *
 * Whose dashboard it is belongs to every query, never to a check made before it. A dashboard of somebody else, one of another
 * organisation, one that does not exist and an id that is no id all give the same answer.
 */
import type { ReadableChange } from '../../../modules/dashboards/consent';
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
/** How long a pending dashboard is kept: longer than any request runs. */
export const PENDING_MS = 60 * 60 * 1000;
export const NO_PLACE_FOUND =
  'other creates of the same person kept taking the place of this one';
/** Hand-overs a dashboard remembers, those of erased people without their name. Past that the oldest entry goes, and that person can no longer get it back. */
export const KEPT_HAND_OVERS = 10;

/** A person in their organisation, as the session names them; never ids a client sent. */
export interface DashboardPerson {
  orgId: string;
  userId: string;
}

/**
 * Whoever asks to see dashboards. `principals`: what a dashboard can be shared with that stands for this person, looked up for
 * this request. Without them the person sees their own only.
 */
export interface DashboardViewer extends DashboardPerson {
  principals?: readonly SharePrincipal[];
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

/** Who took every reader off a dashboard, and when; until it is shared again. */
export interface SharingStopped {
  /** Null once that person was erased. */
  by: string | null;
  at: Date;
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
  sharingStopped: SharingStopped | null;
  /** When the owner took it over; null for one that was never handed over, or is back with whoever made it. */
  ownedSince: Date | null;
  /** Who wrote the current version; null once that person was erased. */
  savedBy: string | null;
  savedAt: Date;
  createdAt: Date;
}

export interface DashboardSummary {
  _id: string;
  /** Somebody else when it is shared with the viewer. */
  ownerUserId: string;
  title: string;
  version: number;
  /** People besides the owner it is shared with; for the owner alone to know. */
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
export type MadeDashboard = DashboardDto & { repeated?: true; pending?: true };

export interface NewDashboard {
  owner: DashboardPerson;
  /** As `checkStored` takes it, but for the tile ids: a new dashboard has given out none, so no tile may name one. */
  definition: unknown;
  /**
   * The same key from the same person makes one dashboard. A key names nothing for anybody else: the same key from another
   * person makes their own. It ends when the dashboard is deleted or handed over.
   */
  repeatKey?: string;
  /**
   * Written so that nothing shows it until `settle` opens it. For a store that cannot hold what a new dashboard rests on
   * (`unitsAreAtomic` is false); another one refuses. What is never settled goes by itself.
   */
  pending?: true;
}

/** What the caller saw; a dashboard that is no longer there has changed meanwhile. */
export interface ExpectedState {
  version: number;
  shareRevision: number;
}

export interface ShareChange {
  add?: SharePrincipal[];
  remove?: SharePrincipal[];
  /** One id for this share, kept with everybody it adds: what it gave can be taken back when it fails, and nothing else. */
  shareId?: string;
}

/** Somebody else's dashboard, as the store gives it to a reader: not who else reads it, nor who saved it. */
export type SharedDashboard = Pick<
  DashboardDto,
  | '_id'
  | 'orgId'
  | 'ownerUserId'
  | 'version'
  | 'definition'
  | 'savedAt'
  | 'ownedSince'
>;

export type OpenDashboard =
  | { relation: 'owner'; dashboard: DashboardDto }
  | { relation: 'reader'; dashboard: SharedDashboard };

/** A save of a shared dashboard that changes what its readers read, and that the owner has not confirmed. Nothing is written. */
export interface Unconfirmed {
  unconfirmed: ReadableChange[];
  readers: number;
}

/** What an administrator may know of somebody's shared dashboard: that there is one, never a word of it. */
export interface SharingSummary {
  _id: string;
  ownerUserId: string;
  /** People besides the owner. */
  readers: number;
  /** When the list of readers last changed. */
  changedAt: Date;
}

/** Which dashboards a hand-over moves. The caller knows who is still there: a reader who has left keeps none alive. */
export type HandedOver = 'all' | { readBy: readonly string[] };

export interface DashboardRepository {
  /**
   * `key-reused`: the person used this key for another definition. The same definition again gives the dashboard made the
   * first time, as it is now, `pending` when it still is; only another pending create is given that one. `too-many`: the person
   * has `MAX_DASHBOARDS`. Throws `DefinitionRefused`.
   */
  create(
    input: NewDashboard,
    tx?: Tx,
  ): Promise<MadeDashboard | 'key-reused' | 'too-many'>;

  /**
   * Opens a pending dashboard in one write, or deletes it (`keep` is false; one that is open already stays). `opened`: by this
   * call. `was-open`: by another one. Null: it is not there.
   */
  settle(
    owner: DashboardPerson,
    id: string,
    keep: boolean,
  ): Promise<'opened' | 'was-open' | null>;

  /**
   * The viewer's own and those shared with one of their principals, last saved first, and the count of all of them; `search`:
   * only those with this text in the title.
   */
  list(
    viewer: DashboardViewer,
    query: { skip: number; limit: number; search?: string },
  ): Promise<{ rows: DashboardSummary[]; total: number }>;

  /** The only method that decides who may open a dashboard: its owner, and whoever it is shared with now. */
  findOpenable(
    viewer: DashboardViewer,
    id: string,
  ): Promise<OpenDashboard | null>;

  /** Those of `ids` that `findOpenable` would open, in no order. */
  findOpenableSummaries(
    viewer: DashboardViewer,
    ids: readonly string[],
  ): Promise<DashboardSummary[]>;

  /**
   * As `findOpenable`, for a write that rests on it (`tx`): the version, and until the unit ends nobody changes who reads the
   * dashboard, saves it, deletes it or hands it over. A standalone MongoDB holds nothing. Null: not theirs to open.
   */
  holdOpenable(
    viewer: DashboardViewer,
    id: string,
    tx?: Tx,
  ): Promise<number | null>;

  /**
   * The next version. A tile without an id gets the next free one; an id this dashboard never gave out is refused
   * (`DefinitionRefused`), and none is given out twice. Null: this person has no such dashboard. Whether somebody reads it is
   * decided inside the write: without `confirmed`, a change of what they read is not written.
   */
  saveVersion(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    definition: unknown,
    confirmed?: boolean,
  ): Promise<DashboardDto | Unconfirmed | 'conflict' | null>;

  /**
   * Who is there already keeps who shared it with them and when. The caller holds each person added as a live member of the
   * organisation, in the same unit of work (`tx`): beside their erase the write would bring them back. `too-many`: more than
   * `MAX_SHARES` after the change.
   */
  setShares(
    owner: DashboardPerson,
    id: string,
    expected: ExpectedState,
    change: ShareChange,
    tx?: Tx,
  ): Promise<DashboardDto | 'conflict' | 'too-many' | null>;

  /**
   * For an administrator, whose role the caller checks: takes every reader off, whoever owns the dashboard, and raises the
   * share revision. Remembers who did it (`by`). Returns the owner, to tell them, and how many read it; null when there is no
   * such dashboard or nobody reads it.
   */
  unshareAll(
    orgId: string,
    id: string,
    by: string,
  ): Promise<{ ownerUserId: string; readers: number } | null>;

  /**
   * Takes back a share that failed after it was written, in one write and whoever owns the dashboard by now: everybody who is
   * `gone`, and whoever has it from the share `shareId`. Nothing when none of them reads it.
   */
  takeBackShare(
    orgId: string,
    id: string,
    what: { shareId: string; gone: readonly string[] },
  ): Promise<void>;

  /** For an administrator, as `unshareAll`: which dashboards of this person somebody else reads, the latest change first. */
  listShared(
    orgId: string,
    userId: string,
    query: { skip: number; limit: number },
  ): Promise<{ rows: SharingSummary[]; total: number }>;

  /** The current version first. Empty when this person has no such dashboard. */
  history(owner: DashboardPerson, id: string): Promise<VersionSummary[]>;

  /** One version, to restore it by a save. Null when it is not kept or not theirs; its definition is null as a dashboard's is. */
  findVersion(
    owner: DashboardPerson,
    id: string,
    version: number,
  ): Promise<Pick<DashboardDto, 'definition'> | null>;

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
