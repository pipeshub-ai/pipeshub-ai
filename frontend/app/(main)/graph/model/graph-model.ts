import type {
  ExpandRequest,
  ExpandResponse,
  GraphEdge,
  GraphNode,
  GraphStatus,
  NodeId,
} from '../types';
import type { Family, Side } from './families';
import { groupKey, layoutAnchorGroups, type Group } from './group-placement';
import { cellKey, placeNodes, type Cell } from './placement';

export type { Group } from './group-placement';

/** Which group an answer fills: the links on one side of its anchors, of one family. */
export interface GroupSpec {
  side: Side;
  family: Family;
}

/**
 * What is on screen, as plain data the renderer draws from. It lives apart from
 * the renderer and from the store (the store holds selection and filters, never
 * nodes). Every function returns a new model.
 */
export interface GraphModel {
  /** Which view this is: a new view (Open, a filter change, a link) gets a new number, so the picture knows to fit it. */
  view: number;
  nodes: Record<NodeId, GraphNode>;
  edges: Record<string, GraphEdge>;
  positions: Record<NodeId, Cell>;
  /** Nodes whose links have been read: what the table may say about them. A node never read has unknown links, not none. */
  expanded: Record<NodeId, true>;
  /** Link groups by `groupKey`: each anchor's neighbours by side and family, their count, and how to read more. */
  groups: Record<string, Group>;
  /** The node the view was opened on: its groups split left and right. */
  centre: NodeId | null;
  /** Some links may be missing (the scan budget ran out). Sticky until the model is reset. */
  incomplete: boolean;
  status: GraphStatus;
}

export const emptyModel = (): GraphModel => ({
  view: 0,
  nodes: {},
  edges: {},
  positions: {},
  expanded: {},
  groups: {},
  centre: null,
  incomplete: false,
  status: 'ready',
});

// Placeholders the parser makes for a file's header and comments carry no behaviour and no name: never shown.
const DROPPED_KINDS = new Set(['header', 'comment']);

const occupiedCells = (positions: Record<NodeId, Cell>): Set<string> =>
  new Set(Object.values(positions).map(cellKey));

/**
 * Fold one group's answer into the model: each anchor's far ends on the spec's side become (or extend) its group,
 * with the server's count and the cursor that continues it, and the anchor's groups are laid out again.
 *
 * An anchor with no cell yet goes at the origin; the first anchor of an empty model is the view's centre.
 */
export function mergeExpand(model: GraphModel, request: ExpandRequest, answer: ExpandResponse, spec: GroupSpec): GraphModel {
  const response = withoutDropped(answer);
  const nodes = { ...model.nodes };
  const edges = { ...model.edges };
  for (const node of response.nodes) nodes[node.id] = { ...nodes[node.id], ...node };
  for (const edge of response.edges) edges[edge.id] = edge;

  let positions = { ...model.positions };
  const unplacedAnchors = request.nodeIds.filter((id) => nodes[id] && !positions[id]);
  Object.assign(positions, placeNodes(occupiedCells(positions), { c: -1, r: 0 }, 1, unplacedAnchors));

  let groups = { ...model.groups };
  const truncated = response.page.truncated;
  // A cursor continues one query: it keeps the types and test setting it was read with, whatever the filters say later.
  const more = truncated && response.page.nextCursor
    ? { cursor: response.page.nextCursor, anchors: request.nodeIds, types: request.edgeTypes, includeTests: request.includeTests }
    : undefined;
  const touched: NodeId[] = [];
  for (const anchor of request.nodeIds) {
    if (!nodes[anchor]) continue;
    const far = response.edges
      .filter((e) => (spec.side === 'in' ? e.to === anchor : e.from === anchor))
      .map((e) => (spec.side === 'in' ? e.from : e.to))
      .filter((id) => id !== anchor && nodes[id]);
    const key = groupKey(anchor, spec.side, spec.family);
    const before = groups[key];
    const members = [...new Set([...(before?.members ?? []), ...far])];
    // An empty group with nothing behind it says nothing: no heading for it.
    if (members.length === 0 && !more) {
      if (before) delete groups[key];
      continue;
    }
    const read = response.anchors.find((a) => a.id === anchor);
    // A counted read knows the number (up to 1,000); a page after it does not change it. Without a count, while
    // pages remain a bound is at least as large as an earlier one (keep the larger), and the last page's is exact.
    const count = read && read.atLeast !== undefined
      ? { total: read.total, exact: !read.atLeast, counted: true }
      : before?.counted
        ? { total: before.total, exact: before.exact, counted: true }
        : truncated
          ? { total: Math.max(read?.total ?? 0, members.length, before && !before.exact ? before.total : 0), exact: false }
          : { total: Math.max(read?.total ?? 0, members.length), exact: true };
    groups[key] = {
      anchor,
      side: spec.side,
      family: spec.family,
      members,
      ...count,
      more,
      head: before?.head,
      tail: before?.tail,
      owns: before?.owns ?? [],
    };
    touched.push(anchor);
  }
  const centre = model.centre ?? request.nodeIds.find((id) => nodes[id]) ?? null;
  for (const anchor of touched) ({ positions, groups } = layoutAnchorGroups(positions, groups, anchor, centre));
  // Anything no group placed (a link between two nodes already drawn brings none) goes right of the origin.
  const stray = Object.keys(nodes).filter((id) => !positions[id]);
  Object.assign(positions, placeNodes(occupiedCells(positions), { c: 0, r: 0 }, 1, stray));

  const expanded = { ...model.expanded };
  for (const id of request.nodeIds) if (nodes[id]) expanded[id] = true;
  return {
    view: model.view,
    nodes,
    edges,
    positions,
    expanded,
    groups,
    centre,
    incomplete: model.incomplete || response.page.incomplete,
    status: response.graphStatus,
  };
}

/** The answer without the placeholders that are never shown, and the links that touch them. */
function withoutDropped(response: ExpandResponse): ExpandResponse {
  const dropped = new Set(response.nodes.filter((n) => n.kind && DROPPED_KINDS.has(n.kind)).map((n) => n.id));
  if (dropped.size === 0) return response;
  return {
    ...response,
    nodes: response.nodes.filter((n) => !dropped.has(n.id)),
    edges: response.edges.filter((e) => !dropped.has(e.from) && !dropped.has(e.to)),
  };
}

/** The groups of one anchor. */
export function groupsOf(model: GraphModel, anchor: NodeId): Group[] {
  return Object.values(model.groups).filter((g) => g.anchor === anchor);
}

/** The group `member` is shown in for `anchor`, if any: how the table says what a row is to the centre. */
export function groupOfMember(model: GraphModel, anchor: NodeId, member: NodeId): Group | undefined {
  return groupsOf(model, anchor).find((g) => g.members.includes(member));
}

/**
 * Drop nodes that no edge touches, except `keep`: a node is in the view because it is linked to something
 * shown, so one left alone by a removal is a trace of what was removed.
 */
export function pruneOrphans(model: GraphModel, keep: readonly NodeId[] = []): GraphModel {
  const linked = new Set<NodeId>(keep);
  for (const e of Object.values(model.edges)) {
    linked.add(e.from);
    linked.add(e.to);
  }
  const orphans = Object.keys(model.nodes).filter((id) => !linked.has(id));
  return removeNodes(model, orphans);
}

/** The model without `ids`, their edges, and anything that pointed at them: groups they anchored, and their places in others. */
export function removeNodes(model: GraphModel, ids: readonly NodeId[]): GraphModel {
  if (ids.length === 0) return model;
  const gone = new Set(ids);
  const keep = <T>(record: Record<string, T>, drop: (key: string, value: T) => boolean): Record<string, T> =>
    Object.fromEntries(Object.entries(record).filter(([key, value]) => !drop(key, value)));
  const groups: Record<string, Group> = {};
  for (const [key, g] of Object.entries(model.groups)) {
    if (gone.has(g.anchor)) continue;
    const anchors = g.more?.anchors.filter((id) => !gone.has(id)) ?? [];
    const members = g.members.filter((id) => !gone.has(id));
    const more = g.more && anchors.length ? { ...g.more, anchors } : undefined;
    // Ids leave on an access re-check: a link the caller can no longer read leaves the count, and a group left
    // with nothing and nothing more to read leaves with its heading.
    if (members.length === 0 && !more) continue;
    groups[key] = {
      ...g,
      members,
      total: Math.max(members.length, g.total - (g.members.length - members.length)),
      owns: g.owns.filter((id) => !gone.has(id)),
      more,
    };
  }
  return {
    ...model,
    nodes: keep(model.nodes, (id) => gone.has(id)),
    edges: keep(model.edges, (_, e) => gone.has(e.from) || gone.has(e.to)),
    positions: keep(model.positions, (id) => gone.has(id)),
    expanded: keep(model.expanded, (id) => gone.has(id)),
    groups,
    centre: model.centre !== null && gone.has(model.centre) ? null : model.centre,
  };
}

/**
 * Drop the ids a revalidation was asked about and did not get back. Nodes added
 * while the call was in flight were not asked about, so they stay. Returns the ids
 * that left, for the selection and the trail.
 */
export function applyVisible(
  model: GraphModel,
  asked: readonly NodeId[],
  visible: readonly NodeId[],
  /** Nodes that stay though nothing links them (the focus). */
  keep: readonly NodeId[] = [],
): { model: GraphModel; /** taken away by the check */ revoked: NodeId[]; /** revoked, and left alone by it (still readable) */ pruned: NodeId[] } {
  const stillVisible = new Set(visible);
  const gone = asked.filter((id) => model.nodes[id] && !stillVisible.has(id));
  if (gone.length === 0) return { model, revoked: [], pruned: [] };
  const after = pruneOrphans(removeNodes(model, gone), keep);
  return { model: after, revoked: gone, pruned: Object.keys(model.nodes).filter((id) => !after.nodes[id] && !gone.includes(id)) };
}

export const nodeCount = (model: GraphModel): number => Object.keys(model.nodes).length;
