import type { ProcessedError } from '@/lib/api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { GraphApi } from './api';
import { classifyGraphFailure, type GraphFailure } from './errors';
import { DEFAULT_FAMILIES, enabledFamilies, SIDES, typesFor, type Side } from './model/families';
import { applyVisible, emptyModel, mergeExpand, pruneOrphans, removeNodes, type GraphModel, type GroupSpec } from './model/graph-model';
import { useGraphStore } from './store';
import {
  MAX_EXPAND_ANCHORS,
  type Direction,
  type ExpandRequest,
  type ExpandResponse,
  type NodeId,
  type PathRequest,
  type PathResponse,
  type ResolveRequest,
  type ResolveResponse,
  type RevalidateRequest,
  type RevalidateResponse,
} from './types';

export interface ExplorerApi {
  expand: (body: ExpandRequest, signal?: AbortSignal) => Promise<ExpandResponse>;
  revalidate: (body: RevalidateRequest, signal?: AbortSignal) => Promise<RevalidateResponse>;
  resolve: (body: ResolveRequest, signal?: AbortSignal) => Promise<ResolveResponse>;
  path?: (body: PathRequest, signal?: AbortSignal) => Promise<PathResponse>;
}

/** The path on screen: from where to where, and whether one was found (and which way it runs). */
export interface PathView {
  from: NodeId;
  to: NodeId;
  found: boolean;
  reversed: boolean;
  /** Not found, and the search stopped at its cap: none within what was searched, not proof there is none. */
  limited?: boolean;
  /** The path's links in the order walked: the answer, kept apart from links an Expand adds to the picture later. */
  hops?: string[];
  /** The ends' names when the search began, for an end the picture does not hold (a searched symbol, no path). */
  names?: { from?: string; to?: string };
}

export interface ExplorerSnapshot {
  model: GraphModel;
  failure: GraphFailure | null;
  /**
   * The server's own words on the failure, when they were written for a reader: for an ambiguous
   * address (409) they name the repositories that match. Null when there are none to show.
   */
  failureDetail: string | null;
  /** Nodes the last Expand or "more" added: 0 means "nothing new", null that it was not one. */
  lastAdded: number | null;
  /** The selected node was taken away by an access re-check; cleared by the next selection or view. */
  selectionGone: boolean;
  loading: boolean;
  /** A move along the trail (the toolbar's arrows, the browser's Back or Forward) is under way: the address waits for where it lands. */
  moving: boolean;
  /** The view is a path between two symbols instead of a node's neighbours. */
  path: PathView | null;
}

/** Neighbours a group shows at first, and adds per "more": enough to read, few enough that no group crowds out another. */
export const GROUP_PAGE = 10;

/** One read of a view: a group (side and family) and the edge types to ask for it. */
export interface GroupRead extends GroupSpec {
  types: string[];
}

type FilterPatch = Parameters<ReturnType<typeof useGraphStore.getState>['setFilters']>[0];

const SIDES_FOR: Record<Direction, Side[]> = { any: [...SIDES], inbound: ['in'], outbound: ['out'] };

/** The filter as the reads use it: one that names no type the explorer knows means the default set, not nothing. */
const effectiveTypes = (edgeTypes: readonly string[]): readonly string[] => (enabledFamilies(edgeTypes).length ? edgeTypes : []);

/**
 * The groups a view reads under the filters: each enabled family on each side the direction shows. One read per
 * group, so a hub's thousand callers cannot fill the page and hide what it calls.
 */
export function groupReads(direction: Direction, edgeTypes: readonly string[]): GroupRead[] {
  const types = effectiveTypes(edgeTypes);
  const families = types.length ? enabledFamilies(types) : [...DEFAULT_FAMILIES];
  return SIDES_FOR[direction].flatMap((side) => families.map((family) => ({ side, family, types: typesFor(family, types) })));
}

/** The knowledge graph's links are not code families: it reads what points in and what points out, unfiltered. */
const KNOWLEDGE_READS: GroupRead[] = SIDES.map((side) => ({ side, family: 'calls' as const, types: [] }));

const directionOf = (side: Side): Direction => (side === 'in' ? 'inbound' : 'outbound');

/** The most nodes one view holds, drawn or not. Past it the person opens a node to start a new view. */
export const MAX_MODEL_NODES = 5000;

const nodeTotal = (model: GraphModel): number => Object.keys(model.nodes).length;

/**
 * Everything the explorer does between the screen and the API: open a node, expand it,
 * continue a truncated read, re-open under new filters, move along the trail, and drop what
 * the server says is no longer visible. It holds the model; the store holds selection,
 * filters and the trail. Plain data in, plain data out, so it is tested without a renderer.
 *
 * A failed call never empties the view: a new view replaces the old one only when its first
 * answer is in, and the trail and the filters move only when that worked.
 */
export class ExplorerController {
  private snapshot: ExplorerSnapshot = { model: emptyModel(), failure: null, failureDetail: null, lastAdded: null, selectionGone: false, loading: false, moving: false, path: null };
  private listeners = new Set<() => void>();
  /** Bumped by every new view, so an answer to a question asked before it is ignored. */
  private generation = 0;
  private views = 0;
  private pending = 0;
  private moves = 0;
  private last: (() => Promise<unknown>) | null = null;
  /** Ids an access re-check removed in this view. An answer that was already on its way must not put them back. */
  private revoked = new Map<NodeId, number>();
  /** Counts re-checks that removed something: a request only has to drop what was revoked after it started. */
  private epoch = 0;
  private filterSeq = 0;
  /** Group reads that failed beside ones that worked, by anchors and group: the view stays partial until they load. */
  private unresolved = new Map<string, { anchors: NodeId[]; read: GroupRead }>();
  /** The filters the view on screen was read with: a failed filter change puts the controls back to these. */
  private drawnFilters: Required<FilterPatch> | null = null;
  /** The model on screen is a found path, not a centre's neighbours: leaving it must re-read the focus. */
  private onPath = false;
  /** Expands in flight, by anchors and cursor: a second click for the same page waits for the first. */
  private inFlight = new Set<string>();
  /** Per expanded node, the nodes its expansions added to the picture: a second double click takes them out again. */
  private brought = new Map<NodeId, Set<NodeId>>();

  constructor(private readonly api: ExplorerApi = GraphApi) {}

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getSnapshot = (): ExplorerSnapshot => this.snapshot;

  /** Ids on screen, for revalidation. */
  ids = (): NodeId[] => Object.keys(this.snapshot.model.nodes);

  /**
   * Make `id` the centre of a new view. Returns whether it worked; when it did not, the old view,
   * the trail and the focus are untouched. With `track` the node joins the trail once it is on screen.
   */
  async open(id: NodeId, { track = true }: { track?: boolean } = {}): Promise<boolean> {
    this.last = () => this.open(id, { track });
    this.generation += 1;
    this.revoked.clear();
    this.inFlight.clear();
    this.brought.clear();
    const ok = await this.readGroups([id], true);
    if (ok && track) useGraphStore.getState().focusOn(id);
    return ok;
  }

  /**
   * Show how `from` reaches `to` as a view of its own: the hops in a row. No path is an answer, said in the
   * panel, and the view it was asked from stays. The trail does not move: Back to the graph re-opens the focus.
   */
  async findPath(from: NodeId, to: NodeId, names?: PathView['names']): Promise<boolean> {
    this.last = () => this.findPath(from, to, names);
    if (!this.api.path) return false;
    this.generation += 1;
    const generation = this.generation;
    this.revoked.clear();
    // As open does: a read the new generation abandons would otherwise keep its guard, and its node could not expand.
    this.inFlight.clear();
    this.brought.clear();
    const startEpoch = this.epoch;
    this.set({ failure: null });
    this.begin();
    try {
      const { includeTests } = useGraphStore.getState();
      const answer = await this.api.path({ source: 'code', fromId: from, toId: to, includeTests });
      if (generation !== this.generation) return false;
      if (!answer.found) {
        this.keepView({ from, to, found: false, reversed: false, limited: Boolean(answer.limited), names });
        return true;
      }
      const model = pathModel(answer, answer.reversed ? to : from);
      // A node an access re-check took while the answer was on its way breaks the path: no hop of it may come back.
      if ([...this.revoked].some(([id, at]) => at > startEpoch && model.nodes[id])) {
        this.keepView({ from, to, found: false, reversed: false, names });
        return true;
      }
      model.view = ++this.views;
      // The path replaces the view: groups the old one could not load are not this one's to retry.
      this.unresolved.clear();
      this.onPath = true;
      const path = { from, to, found: true, reversed: Boolean(answer.reversed), hops: answer.edges.map((e) => e.id), names };
      this.set({ model, path, lastAdded: null, selectionGone: false });
      return true;
    } catch (error) {
      if (generation === this.generation) {
        this.keepView();
        this.fail(error, classifyGraphFailure(error as ProcessedError));
      }
      return false;
    } finally {
      this.end();
    }
  }

  /**
   * A path search that leaves the view on screen (no path, or it failed): that view's partial warning comes back,
   * and the controls go back to the filters it was read with, whatever change the search overtook.
   */
  private keepView(path?: PathView): void {
    this.set({ ...(path ? { path } : {}), failure: this.unresolved.size && !this.onPath ? 'partial' : null });
    if (!this.onPath && this.drawnFilters) useGraphStore.getState().setFilters(this.drawnFilters);
  }

  /** The same, when the second symbol is an address (a search hit) rather than a node on screen. */
  async findPathToAddress(from: NodeId, request: ResolveRequest, names?: PathView['names']): Promise<boolean> {
    this.last = () => this.findPathToAddress(from, request, names);
    // Taken before the wait, so a navigation that starts meanwhile wins and this answer is dropped; and, as open
    // does, the guards of reads this abandons go, even if the lookup then fails and no path search follows.
    this.generation += 1;
    const generation = this.generation;
    this.inFlight.clear();
    this.begin();
    let nodeId: NodeId;
    try {
      ({ nodeId } = await this.api.resolve(request));
    } catch (error) {
      // As openAddress does: an ambiguous name keeps the server's list of the repositories that match.
      if (generation === this.generation) this.fail(error, classifyGraphFailure(error as ProcessedError));
      return false;
    } finally {
      this.end();
    }
    if (generation !== this.generation) return false;
    const to = request.qualifiedName?.replace(/^[a-z_]+:/, '') ?? request.filePath;
    return this.findPath(from, nodeId, { ...names, to: names?.to ?? to });
  }

  /** Leave the path: back to the focus's neighbours. */
  async closePath(): Promise<boolean> {
    if (this.snapshot.path && !this.snapshot.path.found && !this.onPath) {
      // Nothing was drawn for a missing path: the view underneath is still the focus's.
      this.set({ path: null });
      return true;
    }
    return this.reload();
  }

  /**
   * Start from an address (a link from a search hit, a record page, a repo and file). The server turns it
   * into a node id, or says it is not available (hidden and missing are one answer), or that the repo name
   * is ambiguous. Then it opens like any node.
   */
  async openAddress(request: ResolveRequest): Promise<boolean> {
    this.last = () => this.openAddress(request);
    this.generation += 1;
    const generation = this.generation;
    this.set({ failure: null });
    this.begin();
    let nodeId: NodeId;
    try {
      ({ nodeId } = await this.api.resolve(request));
    } catch (error) {
      if (generation === this.generation) this.fail(error, classifyGraphFailure(error as ProcessedError));
      return false;
    } finally {
      this.end();
    }
    if (generation !== this.generation) return false;
    return this.open(nodeId);
  }

  /** Re-open the focus under the current filters. */
  async reload(): Promise<boolean> {
    const { node } = useGraphStore.getState();
    return node ? this.open(node, { track: false }) : true;
  }

  /** Change a filter and re-open. If that fails the filter goes back, so the controls match what is drawn. */
  async applyFilters(patch: FilterPatch): Promise<boolean> {
    return this.withFilters(patch, () => this.reload());
  }

  /** Open `id` under new filters, putting them back as applyFilters does if it cannot open. */
  async openWithFilters(id: NodeId, patch: FilterPatch): Promise<boolean> {
    return this.withFilters(patch, () => this.open(id));
  }

  private async withFilters(patch: FilterPatch, run: () => Promise<boolean>): Promise<boolean> {
    const store = useGraphStore.getState();
    const { direction, edgeTypes, includeTests } = store;
    const seq = ++this.filterSeq;
    store.setFilters(patch);
    const pending = run();
    const generation = this.generation;
    const ok = await pending;
    // Only the newest navigation settles the controls. A later filter change or open (done or still loading) decides
    // them itself: one that worked read the new filters, and a new view that fails puts them back to what is drawn.
    if (ok || seq !== this.filterSeq || generation !== this.generation) return ok;
    useGraphStore.getState().setFilters(this.drawnFilters ?? { direction, edgeTypes, includeTests });
    return ok;
  }

  /**
   * The browser's Back or Forward names a centre and the trail position its history entry was made at. When that
   * position still holds the node, the trail moves to it (however far along), as the toolbar's arrows do, and a
   * Retry repeats the same move; anything else is a new, tracked step.
   */
  async follow(id: NodeId, at?: number): Promise<boolean> {
    return this.whileMoving(async () => {
      const { trail } = useGraphStore.getState();
      // The place the entry names, or if the trail has shifted since (a skipped node, a revoke) the nearest place
      // that still holds the node; a node that is not on the trail at all is a new step.
      const places = trail.flatMap((entry, i) => (entry === id ? [i] : []));
      if (at === undefined || places.length === 0) return this.open(id);
      const place = places.reduce((best, i) => (Math.abs(i - at) < Math.abs(best - at) ? i : best));
      const run = this.open(id, { track: false });
      this.last = () => this.follow(id, at);
      const ok = await run;
      if (ok) this.landOn(id, place);
      return ok;
    });
  }

  /**
   * Make the trail say what the picture shows. A later move or a revoke may have shifted the trail while a load was
   * in flight, so the place counts only if it still holds the node; otherwise the node's own place, or a new step.
   */
  private landOn(id: NodeId, index: number): void {
    const store = useGraphStore.getState();
    const at = store.trail[index] === id ? index : store.trail.indexOf(id);
    if (at >= 0) store.jumpTo(at);
    else store.focusOn(id);
  }

  /** One step along the trail. A node that is no longer available is dropped from it and the next one is tried. */
  async go(step: -1 | 1): Promise<boolean> {
    this.last = () => this.go(step);
    return this.whileMoving(() => this.walkTrail(step));
  }

  private async walkTrail(step: -1 | 1): Promise<boolean> {
    for (let index = useGraphStore.getState().trailIndex + step; ; ) {
      const { trail } = useGraphStore.getState();
      if (index < 0 || index >= trail.length) return false;
      const target = trail[index];
      const run = this.open(target, { track: false });
      this.last = () => this.go(step); // open set it to itself: a Retry has to move along the trail too
      if (await run) {
        this.landOn(target, index);
        return true;
      }
      if (this.snapshot.failure !== 'not-available') return false;
      useGraphStore.getState().forget([target]);
      // Every copy of the node left the trail, so the next candidate is whatever now lies in that direction.
      index = useGraphStore.getState().trailIndex + step;
    }
  }

  /** One hop from `ids`, group by group (any number of ids: sent in requests of at most 20 anchors). */
  async expand(ids: readonly NodeId[]): Promise<void> {
    this.last = () => this.expand(ids);
    await Promise.all(chunk(ids, MAX_EXPAND_ANCHORS).map((anchors) => this.readGroups(anchors, false)));
  }

  /**
   * A double click, as in the data explorer: expands a node, or takes back what expanding it added when it was already
   * expanded. Taking back reads nothing, so it needs no permission check; expanding reads as any expand does.
   */
  async toggle(id: NodeId): Promise<void> {
    if (this.brought.has(id)) this.collapse(id);
    else await this.expand([id]);
  }

  /** Whether `toggle(id)` would collapse it now. */
  canCollapse = (id: NodeId): boolean => this.brought.has(id);

  /**
   * Takes out what expanding `id` brought in, keeping any of it that also links to something else in view (it was reached
   * another way too), the view's centre, and anything that was in view before. The node's groups go with it, so a later
   * expand reads them again from the top rather than from a cursor past what was taken out.
   */
  collapse(id: NodeId): void {
    const brought = this.brought.get(id);
    this.brought.delete(id);
    const { model } = this.snapshot;
    if (!brought || !model.nodes[id]) return;
    const near = new Map<NodeId, Set<NodeId>>();
    for (const e of Object.values(model.edges)) {
      if (!near.has(e.from)) near.set(e.from, new Set());
      if (!near.has(e.to)) near.set(e.to, new Set());
      near.get(e.from)!.add(e.to);
      near.get(e.to)!.add(e.from);
    }
    const out = [...brought].filter(
      (n) => n !== id && n !== model.centre && model.nodes[n] && [...(near.get(n) ?? [])].every((m) => m === id || brought.has(m)),
    );
    const next = removeNodes(model, out);
    const groups = Object.fromEntries(Object.entries(next.groups).filter(([, g]) => g.anchor !== id));
    const expanded = { ...next.expanded };
    delete expanded[id];
    for (const gone of out) this.brought.delete(gone);
    this.set({ model: { ...next, groups, expanded }, lastAdded: null });
    const { selection } = useGraphStore.getState();
    if (selection !== null && out.includes(selection)) useGraphStore.getState().select(null);
  }

  private noteBrought(anchors: readonly NodeId[], before: GraphModel, after: GraphModel): void {
    const added = Object.keys(after.nodes).filter((n) => !before.nodes[n]);
    if (added.length === 0) return;
    // The view's centre is the view itself: it cannot be taken back, only re-opened.
    for (const anchor of anchors.filter((n) => n !== after.centre)) this.brought.set(anchor, new Set([...(this.brought.get(anchor) ?? []), ...added]));
  }

  /** The next page of one group (its "more" row), by group key. */
  async showMore(key: string): Promise<void> {
    const group = this.snapshot.model.groups[key];
    if (!group?.more) return;
    this.last = () => this.showMore(key);
    const read: GroupRead = {
      side: group.side,
      family: group.family,
      // The knowledge graph's reads carry no edge types, so neither does the page that continues one (code types find nothing there).
      types: group.more.types ?? (useGraphStore.getState().graphSource === 'knowledge' ? [] : typesFor(group.family, effectiveTypes(useGraphStore.getState().edgeTypes))),
    };
    await this.readPage(group.more.anchors, read, group.more.cursor, group.more.includeTests);
  }

  /** Do the last thing again (the Retry on a failure); on a partial view, read the groups that did not load. */
  async retry(): Promise<void> {
    if (this.snapshot.failure === 'partial' && this.unresolved.size) {
      await Promise.all([...this.unresolved.values()].map(({ anchors, read }) => this.readGroups(anchors, false, [read])));
      return;
    }
    await this.last?.();
  }

  /**
   * The result of a revalidation: drop the ids that were asked about and not returned, and what only
   * they linked. If the focus went, go back to the nearest trail entry that is still there, or say the
   * view is gone.
   */
  revoke(asked: readonly NodeId[], visible: readonly NodeId[]): void {
    const store = useGraphStore.getState();
    const { model, revoked, pruned } = applyVisible(this.snapshot.model, asked, visible, store.node ? [store.node] : []);
    if (revoked.length === 0) return;
    this.epoch += 1;
    for (const id of revoked) this.revoked.set(id, this.epoch);
    const selectionRevoked = store.selection !== null && revoked.includes(store.selection);
    // A found path that lost a hop is no longer a path the caller can see; Back to the graph still re-reads the focus.
    const { path } = this.snapshot;
    const hopNodes = path?.found ? (path.hops ?? []).flatMap((id) => { const e = this.snapshot.model.edges[id]; return e ? [e.from, e.to] : []; }) : [];
    const pathBroken = hopNodes.some((id) => revoked.includes(id));
    this.set({
      model,
      lastAdded: null,
      selectionGone: selectionRevoked || this.snapshot.selectionGone,
      ...(pathBroken && path ? { path: { ...path, found: false, reversed: false, hops: [] } } : {}),
    });
    const focusLeft = store.node !== null && revoked.includes(store.node);
    // Only what the check took away is forgotten. A node that merely lost its only link to it is still readable:
    // it leaves the picture with the rest of the view, but stays on the trail.
    store.forget(revoked);
    if (store.selection !== null && pruned.includes(store.selection)) useGraphStore.getState().select(null);
    if (focusLeft) void this.restoreFocus();
  }

  /** The person picked something (or nothing): the "selection is gone" message has done its job. */
  acknowledgeSelection(): void {
    if (this.snapshot.selectionGone) this.set({ selectionGone: false });
  }

  /** The access check cannot run for too long: stop showing what could not be confirmed. */
  clear(): void {
    this.generation += 1;
    this.revoked.clear();
    this.inFlight.clear();
    this.brought.clear();
    this.set({ model: emptyModel(), lastAdded: null });
  }

  /** The picture on screen, for a tab to keep while the other one has the page. */
  takeView(): { model: GraphModel; path: PathView | null } {
    return { model: this.snapshot.model, path: this.snapshot.path };
  }

  /** Put back what `takeView` returned. The access re-check then confirms it, as it does for any view. */
  restoreView(view: { model: GraphModel; path: PathView | null }): void {
    this.generation += 1;
    this.revoked.clear();
    this.inFlight.clear();
    this.unresolved.clear();
    this.brought.clear();
    this.onPath = Boolean(view.path?.found);
    this.set({ model: view.model, path: view.path, failure: null, lastAdded: null, selectionGone: false });
  }

  /** Open the focus again (after a clear, or when the one on screen went). */
  async restoreFocus(): Promise<void> {
    for (;;) {
      const { node } = useGraphStore.getState();
      if (!node) {
        this.generation += 1;
        this.set({ model: emptyModel(), failure: 'revoked' });
        return;
      }
      if (await this.open(node, { track: false })) return;
      if (this.snapshot.failure !== 'not-available') return;
      useGraphStore.getState().forget([node]);
    }
  }

  private request(anchors: NodeId[], read: GroupRead, cursor?: string, tests?: boolean): ExpandRequest {
    const includeTests = tests ?? useGraphStore.getState().includeTests;
    return {
      source: useGraphStore.getState().graphSource,
      nodeIds: anchors,
      direction: directionOf(read.side),
      // The knowledge graph has no link families: one read per side, with no type filter.
      ...(read.types.length ? { edgeTypes: read.types } : {}),
      includeTests,
      limit: GROUP_PAGE,
      // A group's first page says how many it has, so its heading can say "Called by · 1,004", not "10+".
      ...(cursor ? { cursor } : { count: true }),
    };
  }

  /**
   * Every group of `anchors` under the filters, read side by side and folded in together, so the picture is laid
   * out once and the same data always gives the same picture. A fresh read starts a new view, which replaces the
   * old one only if some group answered; groups that failed beside ones that worked leave a retry offer.
   */
  private async readGroups(anchors: NodeId[], fresh: boolean, only?: GroupRead[]): Promise<boolean> {
    const { direction, edgeTypes, includeTests } = useGraphStore.getState();
    const generation = this.generation;
    if (!fresh && nodeTotal(this.snapshot.model) >= MAX_MODEL_NODES) {
      this.set({ failure: 'full' });
      return false;
    }
    const reads = only ?? (useGraphStore.getState().graphSource === 'knowledge' ? KNOWLEDGE_READS : groupReads(direction, edgeTypes));
    const requests = reads.map((read) => this.request(anchors, read));
    const startEpoch = this.epoch;
    const key = `${anchors.join(',')}|${only ? reads.map((r) => `${r.side}${r.family}`).join(',') : 'groups'}`;
    if (!fresh) {
      if (this.inFlight.has(key)) return true;
      this.inFlight.add(key);
    }
    this.begin();
    try {
      const settled = await Promise.allSettled(requests.map((request) => this.api.expand(request)));
      if (generation !== this.generation) return false;
      const failures = settled.flatMap((r) => (r.status === 'rejected' ? [r.reason as ProcessedError] : []));
      if (failures.length === settled.length) {
        // A failed read is never an empty graph: what was on screen stays, and the view says so. A retry of groups
        // that are still missing leaves the view partial, so the next Retry reads them again.
        this.set({ failure: only && this.unresolved.size ? 'partial' : classifyGraphFailure(failures[0]) });
        // This is the newest navigation (a stale one returned above): its view did not replace the drawn one, so the
        // controls go back to the filters that one was read with, whichever change moved them.
        if (fresh && this.drawnFilters) useGraphStore.getState().setFilters(this.drawnFilters);
        return false;
      }
      const base = fresh ? emptyModel() : this.snapshot.model;
      let merged = base;
      settled.forEach((result, i) => {
        if (result.status === 'fulfilled') merged = mergeExpand(merged, requests[i], result.value, reads[i]);
      });
      merged = this.withoutRevoked(merged, startEpoch);
      if (fresh) merged.view = ++this.views;
      if (fresh) {
        this.drawnFilters = { direction, edgeTypes, includeTests };
        this.onPath = false;
      }
      if (fresh) this.unresolved.clear();
      if (!fresh) this.noteBrought(anchors, base, merged);
      settled.forEach((result, i) => {
        const at = `${anchors.join(',')}|${reads[i].side}|${reads[i].family}`;
        if (result.status === 'fulfilled') this.unresolved.delete(at);
        else this.unresolved.set(at, { anchors, read: reads[i] });
      });
      this.set({
        model: merged,
        failure: this.unresolved.size ? 'partial' : null,
        lastAdded: fresh ? null : nodeTotal(merged) - nodeTotal(base),
        selectionGone: false,
        ...(fresh ? { path: null } : {}),
      });
      return true;
    } finally {
      // A stale answer must not release the guard of a newer request for the same anchors.
      if (generation === this.generation) this.inFlight.delete(key);
      this.end();
    }
  }

  /** One page of one group, continuing `cursor`. */
  private async readPage(anchors: NodeId[], read: GroupRead, cursor?: string, tests?: boolean): Promise<boolean> {
    const generation = this.generation;
    // A page belongs to the view it was asked for: one opened meanwhile (its generation taken before this began) is not it.
    const view = this.snapshot.model.view;
    const stale = () => generation !== this.generation || this.snapshot.model.view !== view;
    if (nodeTotal(this.snapshot.model) >= MAX_MODEL_NODES) {
      this.set({ failure: 'full' });
      return false;
    }
    const request = this.request(anchors, read, cursor, tests);
    const startEpoch = this.epoch;
    const key = `${anchors.join(',')}|${read.side}|${read.family}|${cursor ?? ''}`;
    if (this.inFlight.has(key)) return true;
    this.inFlight.add(key);
    this.begin();
    try {
      const response = await this.api.expand(request);
      if (stale()) return false;
      const base = this.snapshot.model;
      const merged = this.withoutRevoked(mergeExpand(base, request, response, read), startEpoch);
      this.noteBrought(anchors, base, merged);
      this.set({ model: merged, failure: this.unresolved.size ? 'partial' : null, lastAdded: nodeTotal(merged) - nodeTotal(base), selectionGone: false });
      return true;
    } catch (error) {
      if (stale()) return false;
      const failure = classifyGraphFailure(error as ProcessedError, Boolean(cursor));
      if (failure === 'bad-cursor') {
        // The cursor is only a place in a walk: read the group again from the top, silently.
        this.end();
        const ok = await this.readPage(anchors, read, undefined, tests);
        this.begin();
        return ok;
      }
      // A failed read is never an empty graph: what was on screen stays, and the view says so.
      this.fail(error, failure);
      return false;
    } finally {
      // A stale answer must not release the guard of a newer request for the same page.
      if (generation === this.generation) this.inFlight.delete(key);
      this.end();
    }
  }

  /**
   * `model` without the nodes a re-check removed after the request started, and what only they linked. A request
   * that began after the removal is the server's word on who may see what, and is not second-guessed.
   */
  private withoutRevoked(model: GraphModel, startEpoch: number): GraphModel {
    const gone = [...this.revoked].filter(([id, at]) => at > startEpoch && model.nodes[id]).map(([id]) => id);
    if (gone.length === 0) return model;
    const { node } = useGraphStore.getState();
    return pruneOrphans(removeNodes(model, gone), node ? [node] : []);
  }

  /** Runs a move along the trail with `moving` raised, so a half-done move (a trail compacted before it lands) is never written to the address. */
  private async whileMoving<T>(run: () => Promise<T>): Promise<T> {
    this.moves += 1;
    this.set({ moving: true });
    try {
      return await run();
    } finally {
      this.moves -= 1;
      if (this.moves === 0) this.set({ moving: false });
    }
  }

  private begin(): void {
    this.pending += 1;
    this.set({ loading: true });
  }

  private end(): void {
    this.pending = Math.max(0, this.pending - 1);
    if (this.pending === 0) this.set({ loading: false });
  }

  /**
   * A failed call: what kind, and the server's words with it where they add to the notice. A 409 says
   * which repositories share the name; any other client refusal says why. A 5xx or network failure
   * keeps only the notice (the server's words there are not written for a reader).
   */
  private fail(error: unknown, failure: GraphFailure): void {
    const detail = failure === 'ambiguous' || failure === 'unexpected' ? getUserFacingErrorMessage(error, '') : '';
    this.set({ failure, failureDetail: detail || null });
  }

  private set(patch: Partial<ExplorerSnapshot>): void {
    // A new failure state (or none) drops the words of the last one unless they come with it.
    const reset = 'failure' in patch && !('failureDetail' in patch) ? { failureDetail: null } : {};
    this.snapshot = { ...this.snapshot, ...reset, ...patch };
    for (const listener of this.listeners) listener();
  }
}

function chunk<T>(items: readonly T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));
  return out;
}

/** A path as a model: its nodes in a row in the order the hops run, with nothing to page. */
function pathModel(answer: PathResponse, start: NodeId): GraphModel {
  const model = emptyModel();
  for (const node of answer.nodes) model.nodes[node.id] = node;
  for (const edge of answer.edges) model.edges[edge.id] = edge;
  const order = [start];
  for (const edge of answer.edges) for (const end of [edge.from, edge.to]) if (!order.includes(end)) order.push(end);
  for (const id of Object.keys(model.nodes)) if (!order.includes(id)) order.push(id);
  // Every other node a row down, so the links between them stay readable.
  order.forEach((id, i) => (model.positions[id] = { c: i, r: i % 2 }));
  for (const id of order) model.expanded[id] = true;
  model.centre = start;
  return model;
}
