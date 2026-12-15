import { classifyFailure, type DataExplorerApiType } from './api';
import {
  addPage,
  counts,
  createGraph,
  groupId,
  MAX_NODES,
  removeNodes,
  upsertGroup,
  type ExplorerGraph,
} from './engine/model';
import type {
  Direction,
  EdgeCount,
  ExplorerNode,
  ExplorerSession,
  FailureKind,
  GraphPage,
  GraphSchema,
  NeighbourGroup,
  NodeDetail,
  SearchFilter,
} from './types';
import { REDACTED } from './types';

/** Up to this many neighbours of one edge collection are drawn at once; more become a group to page through. */
export const GROUP_AT = 40;
/** One page when a group or a search is loaded further. */
export const PAGE = 100;

export interface SearchState {
  collection: string;
  filter?: SearchFilter;
  cursor: string | null;
  loaded: number;
}

/** An edge of the view, as the inspector shows it. */
export interface EdgeInfo {
  id: string;
  collection: string;
  from: string;
  to: string;
  fromLabel: string;
  toLabel: string;
  props: Record<string, unknown>;
}

export interface Snapshot {
  schema: GraphSchema | null;
  selected: string | null;
  /** A selected edge; never set together with `selected`. */
  selectedEdge: string | null;
  detail: NodeDetail | null;
  groups: Record<string, NeighbourGroup>;
  search: SearchState | null;
  failure: FailureKind | null;
  /** The view would pass MAX_NODES: the last load was cut. */
  full: boolean;
  busy: number;
  /** Bumped on every change of the graph, so views re-read counts. */
  version: number;
  counts: { nodes: number; edges: number; groups: number };
  /** The last answer, for the Raw view. */
  lastResponse: unknown;
  /** Per collection, the top-level fields with plain values seen on loaded nodes (for collections without a declared schema). */
  seenFields: Record<string, string[]>;
}

type Listener = () => void;

/**
 * What to ask the server and what the graph holds. No React and no drawing: the renderer draws `graph`, the page
 * renders the snapshot. Every read carries the explorer session; a failure is kept and shown, never read as empty.
 */
export class ExplorerController {
  readonly graph: ExplorerGraph = createGraph();
  private session: ExplorerSession | null = null;
  private snap: Snapshot = {
    schema: null, selected: null, selectedEdge: null, detail: null, groups: {}, search: null, failure: null, full: false, busy: 0, version: 0,
    counts: { nodes: 0, edges: 0, groups: 0 }, lastResponse: null, seenFields: {},
  };
  private listeners = new Set<Listener>();
  /** Nodes that moved in the last change; the renderer settles only these. */
  lastAdded: string[] = [];
  /** The node the last added nodes came out of, if any: the renderer grows them from it. */
  lastAnchor: string | null = null;
  /** Asks the page to start a new session (the server said ours is gone). */
  onSessionLost: (() => void) | null = null;

  constructor(private readonly api: DataExplorerApiType) {}

  subscribe = (l: Listener): (() => void) => {
    this.listeners.add(l);
    return () => this.listeners.delete(l);
  };

  getSnapshot = (): Snapshot => this.snap;

  /** Bumped by a new session and by clear(): a read started before either is dropped when it returns. */
  private generation = 0;
  /** Per expanded node, what its expansions brought into the view (nodes and groups): a second double click takes them out. */
  private expanded = new Map<string, Set<string>>();

  setSession(session: ExplorerSession | null): void {
    this.session = session;
    this.generation += 1;
  }

  private set(patch: Partial<Snapshot>, graphChanged = false): void {
    this.snap = {
      ...this.snap,
      ...patch,
      ...(graphChanged ? { version: this.snap.version + 1, counts: counts(this.graph) } : {}),
    };
    for (const l of this.listeners) l();
  }

  /** One read. `fresh` clears the last failure; an expansion clears it once, so a failed batch is not hidden by a later one. */
  private async run<T>(read: (s: ExplorerSession) => Promise<T>, fresh = true): Promise<T | null> {
    const session = this.session;
    if (!session) return null;
    const generation = this.generation;
    this.set({ busy: this.snap.busy + 1, ...(fresh ? { failure: null } : {}) });
    try {
      const out = await read(session);
      if (generation !== this.generation) {
        this.set({ busy: this.snap.busy - 1 });
        return null;
      }
      this.set({ busy: this.snap.busy - 1, lastResponse: out });
      return out;
    } catch (error) {
      if (generation !== this.generation) {
        this.set({ busy: this.snap.busy - 1 });
        return null;
      }
      const failure = classifyFailure(error);
      this.set({ busy: this.snap.busy - 1, failure });
      if (failure === 'session') this.onSessionLost?.();
      return null;
    }
  }

  private room(page: GraphPage): GraphPage {
    const free = MAX_NODES - this.graph.order;
    const fresh = page.nodes.filter((n) => !this.graph.hasNode(n.id));
    if (fresh.length <= free) return page;
    const keep = new Set([...page.nodes.filter((n) => this.graph.hasNode(n.id)), ...fresh.slice(0, Math.max(0, free))].map((n) => n.id));
    this.set({ full: true });
    return { ...page, nodes: page.nodes.filter((n) => keep.has(n.id)), edges: page.edges.filter((e) => this.inView(keep, e.from) && this.inView(keep, e.to)) };
  }

  private inView(keep: Set<string>, id: string): boolean {
    return keep.has(id) || this.graph.hasNode(id);
  }

  private add(page: GraphPage, anchor?: string, also: Partial<Snapshot> = {}): string[] {
    const fitted = this.room(page);
    const added = addPage(this.graph, fitted.nodes, fitted.edges, anchor);
    this.lastAdded = added;
    this.lastAnchor = anchor ?? null;
    this.set({ ...also, seenFields: noteFields(this.snap.seenFields, fitted.nodes) }, true);
    return added;
  }

  async loadSchema(): Promise<void> {
    const schema = await this.run((s) => this.api.schema(s));
    if (schema) this.set({ schema });
  }

  /** A new search replaces nothing: its hits join the view, and "load more" continues it. */
  async search(collection: string, filter?: SearchFilter, limit = PAGE): Promise<string[]> {
    const page = await this.run((s) => this.api.search(s, { collection, filter, limit }));
    if (!page) return [];
    this.add(page);
    this.set({ search: { collection, filter, cursor: page.nextCursor ?? null, loaded: page.nodes.length } });
    return page.nodes.map((n) => n.id);
  }

  async searchMore(limit = PAGE * 5): Promise<void> {
    const cur = this.snap.search;
    if (!cur?.cursor) return;
    const page = await this.run((s) => this.api.search(s, { collection: cur.collection, filter: cur.filter, limit, cursor: cur.cursor! }));
    if (!page) return;
    this.add(page);
    if (this.snap.search === cur) this.set({ search: { ...cur, cursor: page.nextCursor ?? null, loaded: cur.loaded + page.nodes.length } });
  }

  /** Brings one node into the view by its key (or `collection/key`) and selects it. */
  async open(collection: string, key: string): Promise<string | null> {
    const detail = await this.run((s) => this.api.node(s, collection, key));
    if (!detail) return null;
    this.add({ nodes: [detail.node], edges: [] });
    this.set({ selected: detail.node.id, selectedEdge: null, detail });
    return detail.node.id;
  }

  /** Edges carry their stored document already: selecting one reads nothing. */
  selectEdge(id: string | null): void {
    this.set({ selectedEdge: id && this.graph.hasEdge(id) ? id : null, selected: null, detail: null });
  }

  edgeInfo(id: string | null): EdgeInfo | null {
    if (!id || !this.graph.hasEdge(id)) return null;
    const [from, to] = this.graph.extremities(id);
    const a = this.graph.getEdgeAttributes(id);
    return {
      id, collection: a.collection, from, to, props: a.props ?? {},
      fromLabel: this.graph.getNodeAttribute(from, 'label'), toLabel: this.graph.getNodeAttribute(to, 'label'),
    };
  }

  async select(id: string | null): Promise<void> {
    if (!id || id.startsWith('group:')) {
      this.set({ selected: id, selectedEdge: null, detail: null });
      return;
    }
    this.set({ selected: id, selectedEdge: null, detail: this.snap.detail?.node.id === id ? this.snap.detail : null });
    const [collection, key] = splitId(id);
    const detail = await this.run((s) => this.api.node(s, collection, key));
    if (detail && this.snap.selected === id) this.set({ detail });
  }

  /**
   * Expands every edge collection of a node, both ways. Small sets are drawn at once; a large one becomes a group
   * ("+4,210 permission ←") whose double click loads it a page at a time.
   */
  async expand(id: string): Promise<void> {
    if (id.startsWith('group:')) return this.expandGroup(id);
    const generation = this.generation;
    const cleared = () => generation !== this.generation;
    const [collection, key] = splitId(id);
    const detail = this.snap.detail?.node.id === id ? this.snap.detail : await this.run((s) => this.api.node(s, collection, key));
    if (!detail) return;
    if (this.snap.selected === id) this.set({ detail });
    // Every edge collection is read at once and drawn as one change, so all the neighbours spring out together
    // (read one after another, they arrived in waves, one per edge collection).
    const created: Record<string, NeighbourGroup> = {};
    const small: EdgeCount[] = [];
    for (const c of detail.edgeCounts) {
      if (c.count <= GROUP_AT) {
        small.push(c);
        continue;
      }
      const group = newGroup(id, c);
      if (!this.snap.groups[group.id]) {
        upsertGroup(this.graph, group);
        created[group.id] = group;
      }
    }
    this.set({ failure: null });
    const pages = await inBatches(small, EXPAND_PARALLEL, (c) =>
      cleared() ? Promise.resolve(null) : this.run((s) => this.api.expand(s, { collection, id: key, edgeCollection: c.edgeCollection, direction: c.direction, limit: GROUP_AT }), false));
    if (cleared()) return; // cleared or a new session meanwhile: nothing of this expansion comes back
    // Merged now, not copied before the reads: a group paged in meanwhile keeps its cursor and count.
    const added = this.add(mergePages(pages), id, { groups: { ...this.snap.groups, ...created } });
    this.noteExpanded(id, [...added, ...Object.keys(created)]);
  }

  /** A double click, as in Neo4j: expands a node, or collapses it when it is already expanded. */
  toggle(id: string): Promise<void> {
    if (!this.expanded.has(id)) return this.expand(id);
    this.collapse(id);
    return Promise.resolve();
  }

  /**
   * Takes out what expanding `id` brought in, keeping any of it that now also links to something else in view (it was
   * reached another way too) and anything that was already in view before.
   */
  collapse(id: string): void {
    const brought = this.expanded.get(id);
    this.expanded.delete(id);
    if (!brought) return;
    const out = [...brought].filter((n) => n !== id && this.graph.hasNode(n)
      && this.graph.neighbors(n).every((m) => m === id || brought.has(m)));
    if (out.length) this.hide(out);
  }

  private noteExpanded(anchor: string, ids: string[]): void {
    if (!ids.length) return;
    this.expanded.set(anchor, new Set([...(this.expanded.get(anchor) ?? []), ...ids]));
  }

  async expandEdge(id: string, c: Pick<EdgeCount, 'edgeCollection' | 'direction' | 'count' | 'capped'>): Promise<void> {
    const gid = groupId(id, c.edgeCollection, c.direction);
    if (c.count > GROUP_AT) {
      const group = newGroup(id, c);
      if (!this.snap.groups[gid]) {
        upsertGroup(this.graph, group);
        this.set({ groups: { ...this.snap.groups, [gid]: group } }, true);
        this.noteExpanded(id, [gid]);
      }
      return;
    }
    const [collection, key] = splitId(id);
    const page = await this.run((s) => this.api.expand(s, { collection, id: key, edgeCollection: c.edgeCollection, direction: c.direction, limit: GROUP_AT }));
    if (page) this.noteExpanded(id, this.add(page, id));
  }

  async expandGroup(gid: string, limit = PAGE): Promise<void> {
    const group = this.snap.groups[gid];
    if (!group) return;
    const [collection, key] = splitId(group.anchor);
    const page = await this.run((s) =>
      this.api.expand(s, {
        collection, id: key, edgeCollection: group.edgeCollection, direction: group.direction as Direction, limit,
        ...(group.cursor ? { cursor: group.cursor } : {}),
      }));
    if (!page) return;
    const next: NeighbourGroup = { ...group, loaded: group.loaded + page.edges.length, cursor: page.nextCursor ?? null };
    if (!next.cursor) next.total = next.loaded;
    this.noteExpanded(group.anchor, this.add(page, gid));
    upsertGroup(this.graph, next);
    const groups = { ...this.snap.groups };
    if (this.graph.hasNode(gid)) groups[gid] = next;
    else delete groups[gid];
    this.set({ groups }, true);
  }

  hide(ids: string[]): void {
    removeNodes(this.graph, ids);
    for (const id of ids) this.expanded.delete(id);
    const groups = Object.fromEntries(Object.entries(this.snap.groups).filter(([g, v]) => this.graph.hasNode(g) && this.graph.hasNode(v.anchor)));
    const selected = this.snap.selected && this.graph.hasNode(this.snap.selected) ? this.snap.selected : null;
    this.lastAdded = [];
    const selectedEdge = this.snap.selectedEdge && this.graph.hasEdge(this.snap.selectedEdge) ? this.snap.selectedEdge : null;
    this.set({ groups, selected, selectedEdge, detail: selected ? this.snap.detail : null }, true);
  }

  clear(): void {
    this.generation += 1;
    this.graph.clear();
    this.expanded.clear();
    this.lastAdded = [];
    this.set({ groups: {}, selected: null, selectedEdge: null, detail: null, search: null, full: false, lastResponse: null }, true);
  }

  dismissFailure(): void {
    this.set({ failure: null, full: false });
  }
}

/** Edge collections an expansion reads at the same time; more wait for the next batch (the server rate-limits reads). */
const EXPAND_PARALLEL = 6;

function newGroup(anchor: string, c: Pick<EdgeCount, 'edgeCollection' | 'direction' | 'count' | 'capped'>): NeighbourGroup {
  return {
    id: groupId(anchor, c.edgeCollection, c.direction), anchor, edgeCollection: c.edgeCollection, direction: c.direction,
    total: c.count, loaded: 0, capped: c.capped, cursor: null,
  };
}

/** Runs `f` over `items`, at most `size` at a time, keeping the order. */
async function inBatches<T, R>(items: T[], size: number, f: (item: T) => Promise<R>): Promise<R[]> {
  const out: R[] = [];
  for (let i = 0; i < items.length; i += size) out.push(...(await Promise.all(items.slice(i, i + size).map(f))));
  return out;
}

/** One page from several (failed reads left out); a node reached through two edge collections appears once. */
export function mergePages(pages: (GraphPage | null)[]): GraphPage {
  const nodes = new Map<string, GraphPage['nodes'][number]>();
  const edges = new Map<string, GraphPage['edges'][number]>();
  for (const p of pages) {
    for (const n of p?.nodes ?? []) if (!nodes.has(n.id)) nodes.set(n.id, n);
    for (const e of p?.edges ?? []) edges.set(e.id, e);
  }
  return { nodes: [...nodes.values()], edges: [...edges.values()], nextCursor: null };
}

/** `collection/key` → [collection, key]; a key may hold slashes. */
export function splitId(id: string): [string, string] {
  const i = id.indexOf('/');
  return i < 0 ? ['', id] : [id.slice(0, i), id.slice(i + 1)];
}

const FIELD_NAME = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
/** Seen fields kept per collection: enough for any real document, bounded for odd ones. */
const SEEN_FIELDS_MAX = 200;

/**
 * Adds the top-level field names of `nodes` to `seen`, per collection: only fields a search could filter on (a plain
 * name, a plain value). A masked value means a secret field, which a search refuses, so it is never offered.
 */
/** The server's rule for a key that names a secret (redaction.py `_SECRET_KEY`): such a field is never offered for search. */
const SECRET_KEY = new RegExp(
  'pass(word|phrase|wd)?$|secret|token|api_?key|credential|private_?key|access_?key|cookie|signature|encrypted|'
    + '^auth(orization)?$|^(salt|otp|pin|totp|hash|hmac|session_?key|bearer)$',
  'i',
);

export function secretKey(key: string): boolean {
  return SECRET_KEY.test(key.replace(/[-\s]/g, '_'));
}

export function noteFields(seen: Record<string, string[]>, nodes: ExplorerNode[]): Record<string, string[]> {
  let out = seen;
  for (const n of nodes) {
    if (!n.props) continue;
    const have = new Set(out[n.collection] ?? []);
    const before = have.size;
    for (const [k, v] of Object.entries(n.props)) {
      if (have.size >= SEEN_FIELDS_MAX) break;
      const plain = typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean';
      if (plain && v !== REDACTED && FIELD_NAME.test(k) && !secretKey(k)) have.add(k);
    }
    if (have.size !== before) out = { ...out, [n.collection]: [...have].sort() };
  }
  return out;
}
