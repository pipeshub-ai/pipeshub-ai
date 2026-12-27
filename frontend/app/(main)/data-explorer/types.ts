/** A node as the server sends it: `id` is `collection/key`. `props` is the stored document, already redacted. */
export interface ExplorerNode {
  id: string;
  collection: string;
  key: string;
  label: string;
  props: Record<string, unknown> | null;
  /** An edge points at a node that does not exist. */
  missing: boolean;
}

export interface ExplorerEdge {
  id: string;
  collection: string;
  from: string;
  to: string;
  props: Record<string, unknown>;
}

export interface GraphPage {
  nodes: ExplorerNode[];
  edges: ExplorerEdge[];
  nextCursor?: string | null;
}

/** What the server puts in place of a secret value. */
export const REDACTED = '[redacted]';

export interface FieldInfo {
  name: string;
  /** JSON Schema type, or "any". */
  type: string;
}

export interface CollectionCount {
  name: string;
  count: number;
  capped: boolean;
  /** Node collections: the fields a search can filter on, from the declared schema (secrets left out), `id` first. */
  fields?: FieldInfo[];
}

export interface GraphSchema {
  nodeCollections: CollectionCount[];
  edgeCollections: CollectionCount[];
}

export type Direction = 'out' | 'in';

export interface EdgeCount {
  edgeCollection: string;
  direction: Direction;
  count: number;
  capped: boolean;
}

export interface NodeDetail {
  node: ExplorerNode;
  edgeCounts: EdgeCount[];
}

export type FilterOp = 'eq' | 'prefix' | 'contains';

export interface SearchFilter {
  field: string;
  op: FilterOp;
  value: string;
}

export interface SearchRequest {
  collection: string;
  filter?: SearchFilter;
  limit?: number;
  cursor?: string;
}

export interface ExpandRequest {
  collection: string;
  id: string;
  edgeCollection: string;
  direction: Direction;
  limit?: number;
  cursor?: string;
}

export type SessionReason = 'debugging' | 'incident' | 'support' | 'development';

export interface ExplorerStatus {
  enabled: boolean;
  reasons: SessionReason[];
  session: { defaultMinutes: number; maxMinutes: number };
  limits: { countCap: number; searchMax: number; neighboursMax: number };
}

export interface ExplorerSession {
  token: string;
  /** Epoch milliseconds. */
  expiresAt: number;
  sessionId: string;
  reason: SessionReason;
}

export type ViewMode = 'graph' | 'table' | 'raw';

/**
 * A stand-in for the neighbours of one edge collection that were not drawn: `remaining` of `total` are still to load,
 * from `cursor`. Its id is `group:<anchor>|<edge collection>|<direction>`.
 */
export interface NeighbourGroup {
  id: string;
  anchor: string;
  edgeCollection: string;
  direction: Direction;
  total: number;
  loaded: number;
  capped: boolean;
  cursor: string | null;
}

/** Why a read failed, in the words the page uses. */
export type FailureKind = 'session' | 'refused' | 'off' | 'notFound' | 'tooSlow' | 'rateLimited' | 'unavailable' | 'invalid';
