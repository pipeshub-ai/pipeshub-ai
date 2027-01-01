/** A saved dashboard says what to count, never what was counted (contracts/dashboards). */
export interface DashboardDefinition {
  schemaVersion: 1;
  title: string;
  /** `viewer`: the zone of whoever is looking. */
  timezone: string;
  /** Null: only when asked. */
  refreshSeconds: number | null;
  /** Absent in a dashboard that is shared with the person, or `withheld`: what it asks for is told in words only. */
  queries?: Record<string, { where?: unknown[] }>;
  tiles: TileDefinition[];
}

export type TileType = 'number' | 'table' | 'bar' | 'line' | 'text';
export type TileWidth = 'third' | 'half' | 'full';

/** One tile. A tile of a newer version may hold parts this page does not know, so all but the id may be missing. */
export interface TileDefinition {
  id: string;
  type?: TileType;
  title?: string;
  width?: TileWidth;
  query?: string;
  measure?: { op: 'sum' | 'min' | 'max' | 'avg'; field: string };
  columns?: string[];
  rows?: number;
  group_by?: { field?: string; person_role?: string; month?: string };
  text?: string;
}

export interface DashboardSummary {
  id: string;
  title: string;
  savedAt: string;
  /** `reader`: somebody else's, shared with the person. */
  relation: 'owner' | 'reader';
  /** How many people read it besides the owner; only on the person's own. */
  readers?: number;
  owner?: { name: string | null };
}

export interface DashboardList {
  items: DashboardSummary[];
  pagination: { page: number; limit: number; totalCount: number; totalPages: number };
}

interface OpenedDashboard {
  id: string;
  version: number;
  /** Null when the server cannot read what is stored: a newer version wrote it. */
  definition: DashboardDefinition | null;
  description: DashboardDescription | null;
  /** Why there is no description now, though there will be one later. */
  descriptionReason?: 'unavailable' | 'too_many_requests';
}

/** Who reads the person's own dashboard, as the server gives it after each change. */
export interface SharingState {
  /** Goes up with every change of who it is shared with; a save names it beside the version. */
  shareRevision: number;
  /** `name` is null for somebody who is no member any more. */
  readers?: { id: string; name: string | null; since: string }[];
  /** An administrator took every reader off, until it is shared again. */
  sharingStopped?: { by: string | null; at: string } | null;
}

export interface OwnDashboard extends OpenedDashboard, SharingState {
  relation: 'owner';
  /** Why the definition came without its queries. `not_visible`: it names something the person cannot open. */
  withheld?: 'not_visible' | 'unknown' | null;
}

/** Somebody else's, shared with the person: to read, with numbers of their own. */
export interface SharedDashboard extends OpenedDashboard {
  relation: 'reader';
  /** `since`: when they took it over from somebody who left. */
  owner: { name: string | null; since: string | null };
}

export type Dashboard = OwnDashboard | SharedDashboard;

/** A piece of a sentence. `plain` is the product's own word; anything else was written by somebody else. */
export interface SentencePart {
  text: string;
  kind: 'plain' | 'value' | 'person' | 'container' | 'parent';
}

export interface TileDescription {
  tile: string;
  status: 'ok' | 'unsupported';
  reason?: string;
  sentence?: SentencePart[];
  /** The tile names something this person cannot open; that part is not counted. */
  namesNothingYouCanOpen?: boolean;
}

export interface DashboardDescription {
  tiles: TileDescription[];
  /** How the tiles are to be asked for: one request per entry. `keyed`: its query names something by its key. */
  requests: { tiles: string[]; keyed: boolean }[];
}

export interface TileGroup {
  key: string;
  label: string | null;
  count: number;
}

export type CellValue = string | number | null | (string | number)[];

export interface TileRow {
  id: string;
  title: string | null;
  url: string | null;
  app: string | null;
  cells: Record<string, CellValue>;
}

export type TileReason =
  | 'at_least'
  | 'source_unsettled'
  | 'unfinished'
  | 'undecided'
  | 'nothing_visible'
  | 'no_account_matched'
  | 'too_slow'
  | 'unavailable'
  | 'too_broad'
  | 'switched_off'
  | 'people_not_allowed'
  | 'store_cannot_answer'
  | 'limited_to_folders'
  | 'collection_and_folder'
  | 'needs_repair'
  | 'newer_version';

/** What a tile shows now. A part that is absent is none, 0 or not so; on a bar, `otherGroups` absent is "not known". */
export interface TileResult {
  tile: string;
  type: TileType | null;
  status: 'ok' | 'partial' | 'failed' | 'unsupported';
  reason: TileReason | null;
  value: number | null;
  total?: number;
  /** Found so far, beside a value that is not shown. Never drawn as the value. */
  lowerBound?: number;
  undecided?: number;
  withoutNumber?: number;
  lacking?: Record<string, number>;
  neverCarried?: Record<string, number>;
  archivedNotCounted?: number;
  groups?: TileGroup[];
  otherGroups?: number;
  ungrouped?: number;
  groupsCapped?: boolean;
  olderRecords?: number;
  rows?: TileRow[];
  nextPageMark?: string;
  checkAgainAfterSeconds?: number;
  sentence?: SentencePart[];
}

export interface TileSource {
  name: string | null;
  lastSyncedAt: number | null;
}

export interface ResultsAnswer {
  tiles: TileResult[];
  /** The server's time as it answered. */
  now?: number;
  timezone?: string;
  timezoneOf?: 'viewer' | 'dashboard';
  narrowed?: boolean;
  sources?: TileSource[];
  moreSources?: number;
}

export interface ResultsRequest {
  version: number;
  timezone: string;
  tiles: string[];
  pageMarks?: { tile: string; mark: string }[];
  /** Asks once more, with more time, for tiles that came back too slow. */
  followUp?: true;
  /** The person pressed refresh. */
  askedByPerson?: true;
}

/** Whether this workspace can serve dashboards, and what is missing when it cannot. */
export interface DashboardCapabilities {
  available: boolean;
  reasons: string[];
}

/** A change that others would read: a tile of what is saved, or `tile: null` for the dashboard itself. */
export interface ReaderChange {
  tile: string | number | null;
  /** Names of the contract's parts; `added` or `removed` for a whole tile. */
  parts: string[];
  title?: string;
  text?: string;
  /** Absent for a text, for a tile that cannot be counted here, and while it cannot be read. */
  sentence?: SentencePart[];
}

export interface ReadersAsked {
  readers: number;
  /** Sent back as `confirmAudience`: the yes is for these readers. */
  shareRevision: number;
  changes: ReaderChange[];
}

/** People to add or take off, and the state the person saw. */
export interface ReadersChange {
  version: number;
  shareRevision: number;
  people: string[];
}

/** A tile of a draft: its id or, for a new one, its place in the list. */
export type DraftTile = string | number;

export interface DraftDescription {
  tiles: (Omit<TileDescription, 'tile'> & { tile: DraftTile })[];
  requests: { tiles: DraftTile[]; keyed: boolean }[];
}

export type DraftRequest = Omit<ResultsRequest, 'version' | 'tiles' | 'pageMarks'> & {
  definition: unknown;
  tiles: DraftTile[];
  pageMarks?: { tile: DraftTile; mark: string }[];
};

export type DraftResults = Omit<ResultsAnswer, 'tiles'> & { tiles: (Omit<TileResult, 'tile'> & { tile: DraftTile })[] };

export interface SaveRequest {
  definition: unknown;
  /** The answer that suggested it, for the audit log. */
  suggestedIn?: { conversationId: string; messageId: string; proposalId: string };
}

/** What a change was made from; the server refuses it when that is no longer how things are. */
export interface SeenState {
  version: number;
  shareRevision: number;
  /** The `shareRevision` of the readers whose new words the person said yes to. */
  confirmAudience?: number;
}

export interface DashboardVersion {
  version: number;
  title: string;
  savedAt: string;
}

/** A report that was made of a dashboard: the values of one moment, kept as a file. */
export interface MadeReport {
  id: string;
  /** Why only its maker may open it; empty when it can be shared. `tile` is null where the whole report is the cause. */
  onlyForMaker: OnlyForMaker[];
}

export interface OnlyForMaker {
  reason: string;
  tile?: string | null;
}

export interface SavedDashboard {
  dashboard: { id: string; version: number };
  /** The same suggestion was saved earlier. */
  savedBefore: boolean;
}
