/** A saved dashboard says what to count, never what was counted (contracts/dashboards). */
export interface DashboardDefinition {
  schemaVersion: 1;
  title: string;
  /** `viewer`: the zone of whoever is looking. */
  timezone: string;
  /** Null: only when asked. */
  refreshSeconds: number | null;
  queries: Record<string, { where?: unknown[] }>;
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
}

export interface DashboardList {
  items: DashboardSummary[];
  pagination: { page: number; limit: number; totalCount: number; totalPages: number };
}

export interface Dashboard {
  id: string;
  version: number;
  /** Goes up with every change of who it is shared with; a save names it beside the version. */
  shareRevision: number;
  /** Null when the server cannot read what is stored: a newer version wrote it. */
  definition: DashboardDefinition | null;
  description: DashboardDescription | null;
  /** Why there is no description now, though there will be one later. */
  descriptionReason?: 'unavailable' | 'too_many_requests';
}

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
  /** What is missing is a source that could not be read: a narrower filter finds no more of it. */
  leftOut?: boolean;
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

export interface SavedDashboard {
  dashboard: { id: string; version: number };
  /** The same suggestion was saved earlier. */
  savedBefore: boolean;
}
