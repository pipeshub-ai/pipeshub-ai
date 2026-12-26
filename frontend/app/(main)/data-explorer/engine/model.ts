import Graph from 'graphology';
import type { ExplorerEdge, ExplorerNode, NeighbourGroup } from '../types';
import { colourFor, GROUP_COLOUR, MISSING_COLOUR } from './palette';

export interface NodeAttrs {
  x: number;
  y: number;
  size: number;
  label: string;
  color: string;
  collection: string;
  kind: 'node' | 'group';
  missing?: boolean;
  /** Lowercase text "find in view" matches: caption, id, collection and property values (see findText). */
  find?: string;
  /** ForceAtlas2 leaves a fixed node where it is. */
  fixed?: boolean;
  pinned?: boolean;
}

export interface EdgeAttrs {
  collection: string;
  size: number;
  color: string;
  label: string;
  /** The stored edge document, already redacted by the server. */
  props?: Record<string, unknown>;
  find?: string;
}

export type ExplorerGraph = Graph<NodeAttrs, EdgeAttrs>;

export const NODE_SIZE = 5;
export const GROUP_SIZE = 9;
/** The most nodes one view holds; past it an expansion is refused with a notice. */
export const MAX_NODES = 50_000;

export function createGraph(): ExplorerGraph {
  return new Graph<NodeAttrs, EdgeAttrs>({ multi: true, type: 'directed', allowSelfLoops: true });
}

/** Distance between neighbouring points of a placement, in graph units (sizes are in screen pixels, so this only sets the shape). */
export const SPACING = 10;

/**
 * Where the `index`-th new node first appears: on a sunflower (Vogel) spiral around a centre, which fills a disc evenly
 * whatever the count. Around the node it came from, so it grows out of it; around the origin when it came from a
 * search. Deterministic, so the same answer lays out the same way.
 */
export function placeAround(cx: number, cy: number, index: number, spacing = SPACING): { x: number; y: number } {
  const r = spacing * Math.sqrt(index + 1);
  const angle = index * 2.399963229728653; // the golden angle
  return { x: cx + r * Math.cos(angle), y: cy + r * Math.sin(angle) };
}

/** Neighbours' first ring is this far from their anchor (about 160 px at the rich view's natural scale). */
export const RING = SPACING * 3.5;
/** Between two neighbours on a ring, and between rings: a disc and a gap. */
const RING_STEP = NODE_SIZE * 3.2;

/**
 * Where the `index`-th of `count` new neighbours goes, on rings around their anchor as Neo4j's layout settles them. When
 * the anchor already has neighbours in view (`away` is the direction away from them), a ring that is not full fans out
 * on that side, so the new ones do not land on the node they were reached from.
 */
export function placeRing(cx: number, cy: number, index: number, count: number, away: number | null): { x: number; y: number } {
  let r = RING;
  let first = 0;
  for (;;) {
    const cap = Math.max(6, Math.floor((2 * Math.PI * r) / RING_STEP));
    if (index < first + cap) {
      const inRing = Math.min(cap, count - first);
      const i = index - first;
      const angle = away !== null && inRing < cap
        ? away + (i - (inRing - 1) / 2) * (RING_STEP / r)
        : (i / inRing) * 2 * Math.PI - Math.PI / 2 + (away ?? 0);
      return { x: cx + r * Math.cos(angle), y: cy + r * Math.sin(angle) };
    }
    first += cap;
    r += RING_STEP;
  }
}

/** The direction from the mean of a node's neighbours in view to the node; null when it has none. */
function awayFromNeighbours(graph: ExplorerGraph, id: string): number | null {
  const { x, y } = graph.getNodeAttributes(id);
  let sx = 0;
  let sy = 0;
  let n = 0;
  graph.forEachNeighbor(id, (_m, a) => {
    sx += a.x;
    sy += a.y;
    n += 1;
  });
  if (!n || (sx / n === x && sy / n === y)) return null;
  return Math.atan2(y - sy / n, x - sx / n);
}

function nodeSize(graph: ExplorerGraph, id: string): number {
  // Hubs grow a little with their degree in the view, so they read as hubs.
  return Math.min(NODE_SIZE + Math.log2(1 + graph.degree(id)) * 1.6, NODE_SIZE * 3);
}

/**
 * Adds a page of nodes and edges; returns the ids that were new. Existing nodes keep their place and attributes; a
 * node seen earlier as missing becomes real when a later page has it. Edges whose ends are not in the view are kept
 * out (the page always carries both ends, so this is only a guard).
 */
export function addPage(
  graph: ExplorerGraph,
  nodes: ExplorerNode[],
  edges: ExplorerEdge[],
  anchor?: string,
): string[] {
  const added: string[] = [];
  const fresh = nodes.filter((n) => !graph.hasNode(n.id));
  const centre = anchor && graph.hasNode(anchor) ? graph.getNodeAttributes(anchor) : null;
  // Neighbours go on rings around their anchor; search hits continue the spiral where the view ends.
  const away = centre ? awayFromNeighbours(graph, anchor!) : null;
  fresh.forEach((n, i) => {
    const at = centre ? placeRing(centre.x, centre.y, i, fresh.length, away) : placeAround(0, 0, graph.order);
    graph.addNode(n.id, {
      ...at,
      size: NODE_SIZE,
      label: n.label,
      color: n.missing ? MISSING_COLOUR : colourFor(n.collection),
      collection: n.collection,
      kind: 'node',
      missing: n.missing,
      find: findText(n.label, n.id, n.collection, n.props),
    });
    added.push(n.id);
  });
  for (const n of nodes) {
    if (graph.hasNode(n.id) && graph.getNodeAttribute(n.id, 'missing') && !n.missing) {
      graph.mergeNodeAttributes(n.id, {
        missing: false, label: n.label, color: colourFor(n.collection), find: findText(n.label, n.id, n.collection, n.props),
      });
    }
  }
  for (const e of edges) {
    if (graph.hasEdge(e.id) || !graph.hasNode(e.from) || !graph.hasNode(e.to)) continue;
    graph.addDirectedEdgeWithKey(e.id, e.from, e.to, {
      collection: e.collection, size: 1.2, color: '', label: e.collection, props: e.props,
      find: findText(e.collection, e.id, e.collection, e.props),
    });
  }
  for (const id of new Set([...added, ...edges.flatMap((e) => [e.from, e.to])])) {
    if (graph.hasNode(id) && graph.getNodeAttribute(id, 'kind') === 'node') graph.setNodeAttribute(id, 'size', nodeSize(graph, id));
  }
  return added;
}

/** Longest text kept per item for find in view: enough for names, ids and short fields, bounded for 50,000 nodes. */
const FIND_TEXT_MAX = 2000;

/** What find in view matches an item by, lowercased: its caption, id, collection and stored properties (already redacted). */
export function findText(label: string, id: string, collection: string, props: Record<string, unknown> | null | undefined): string {
  const doc = props ? JSON.stringify(props) : '';
  return `${label} ${id} ${collection} ${doc}`.slice(0, FIND_TEXT_MAX).toLowerCase();
}

/** The nodes (groups left out) and edges of the view whose text contains `query`, in view order; nothing for a blank query. */
export function findInView(graph: ExplorerGraph, query: string): { nodes: string[]; edges: string[] } {
  const q = query.trim().toLowerCase();
  if (!q) return { nodes: [], edges: [] };
  const nodes: string[] = [];
  const edges: string[] = [];
  graph.forEachNode((id, a) => {
    if (a.kind === 'node' && a.find?.includes(q)) nodes.push(id);
  });
  graph.forEachEdge((id, a) => {
    if (a.find?.includes(q)) edges.push(id);
  });
  return { nodes, edges };
}

export function groupLabel(group: NeighbourGroup): string {
  const left = group.total - group.loaded;
  return `+${left.toLocaleString()}${group.capped ? '+' : ''} ${group.edgeCollection} ${group.direction === 'out' ? '→' : '←'}`;
}

/** A stand-in node for neighbours not drawn yet, tied to its anchor by an edge in the same direction. */
export function upsertGroup(graph: ExplorerGraph, group: NeighbourGroup): void {
  if (group.loaded >= group.total && !group.cursor) {
    if (graph.hasNode(group.id)) graph.dropNode(group.id);
    return;
  }
  if (!graph.hasNode(group.id)) {
    const a = graph.getNodeAttributes(group.anchor);
    const at = placeAround(a.x, a.y, 2 + graph.degree(group.anchor));
    graph.addNode(group.id, { ...at, size: GROUP_SIZE, label: groupLabel(group), color: GROUP_COLOUR, collection: group.edgeCollection, kind: 'group' });
    const [from, to] = group.direction === 'out' ? [group.anchor, group.id] : [group.id, group.anchor];
    graph.addDirectedEdgeWithKey(`${group.id}:edge`, from, to, { collection: group.edgeCollection, size: 1, color: '', label: group.edgeCollection });
  } else {
    graph.setNodeAttribute(group.id, 'label', groupLabel(group));
  }
}

export const groupId = (anchor: string, edgeCollection: string, direction: string) => `group:${anchor}|${edgeCollection}|${direction}`;

/** Removes nodes and anything left hanging: groups whose anchor went. */
export function removeNodes(graph: ExplorerGraph, ids: string[]): void {
  for (const id of ids) if (graph.hasNode(id)) graph.dropNode(id);
  graph.forEachNode((id, a) => {
    if (a.kind === 'group' && graph.degree(id) === 0) graph.dropNode(id);
  });
}

export function counts(graph: ExplorerGraph): { nodes: number; edges: number; groups: number } {
  let groups = 0;
  graph.forEachNode((_, a) => {
    if (a.kind === 'group') groups += 1;
  });
  return { nodes: graph.order - groups, edges: graph.size - groups, groups };
}
