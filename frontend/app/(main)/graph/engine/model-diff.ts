import type { ElementDefinition } from 'cytoscape';
import { familyOf } from '../model/families';
import type { GraphModel, Group } from '../model/graph-model';
import { displayLabels } from '../model/labels';
import { COLUMN_PX, ROW_PX, type Cell } from '../model/placement';
import type { GraphEdge } from '../types';

/**
 * The words the picture writes that are not data: a group's heading, its "more" row and a link's verb. Given by the
 * page (they are translated); the engine and this diff never compose copy themselves.
 */
export interface EngineLabels {
  head: (group: Group) => string;
  more: (group: Group) => string;
  verb: (edge: GraphEdge) => string;
}

export const PLAIN_LABELS: EngineLabels = {
  head: (g) => `${g.side}:${g.family} ${g.total}${g.exact ? '' : '+'}`,
  more: (g) => `more ${g.family}`,
  verb: (e) => e.type.toLowerCase(),
};

const px = (cell: Cell) => ({ x: cell.c * COLUMN_PX, y: cell.r * ROW_PX });

// shortcut: widths are estimated from the label's length (Cytoscape's `width: label` leaves nodes added before their
// label is measured at zero width, so never drawn); measure the text on a canvas if long names look cramped.
const width = (label: string, px: number) => Math.round(label.length * px * 0.6);

/** The id a group's heading and "more" row are drawn under. Never a node id: revalidation never sees them. */
export const headId = (key: string): string => `group-head:${key}`;
export const moreId = (key: string): string => `group-more:${key}`;

/**
 * The model as the picture is allowed to show it: the first `cap` nodes (in the order they arrived, so
 * what is already drawn stays drawn), the edges between them and the groups they anchor. The table lists everything.
 */
export function capModel(model: GraphModel, cap: number): GraphModel {
  const ids = Object.keys(model.nodes);
  if (ids.length <= cap) return model;
  const keep = new Set(ids.slice(0, cap));
  return {
    ...model,
    nodes: Object.fromEntries(ids.slice(0, cap).map((id) => [id, model.nodes[id]])),
    edges: Object.fromEntries(Object.entries(model.edges).filter(([, e]) => keep.has(e.from) && keep.has(e.to))),
    groups: Object.fromEntries(Object.entries(model.groups).filter(([, g]) => keep.has(g.anchor))),
  };
}

export interface ModelDiff {
  addNodes: ElementDefinition[];
  addEdges: ElementDefinition[];
  removeIds: string[];
  /** Nodes whose label or kind changed (a fuller record arrived, or a name became ambiguous), and decorations whose words changed. */
  updateNodes: { id: string; data: Record<string, unknown> }[];
  /** Elements drawn before that sit on a different cell now: a new view, or a group that grew and was laid out again. */
  moveNodes: { id: string; position: { x: number; y: number } }[];
}

interface Drawn {
  data: Record<string, unknown>;
  cell: Cell;
}

/** Every node and group decoration the model draws, by element id. */
function drawnNodes(model: GraphModel, labels: EngineLabels): Map<string, Drawn> {
  const out = new Map<string, Drawn>();
  const names = displayLabels(model.nodes, model.edges);
  for (const [id, n] of Object.entries(model.nodes)) {
    out.set(id, { cell: model.positions[id] ?? { c: 0, r: 0 }, data: { id, label: names[id], w: width(names[id], 12), wf: width(names[id], 14), kind: n.kind ?? '', file: n.file ?? '', line: n.line } });
  }
  for (const [key, g] of Object.entries(model.groups)) {
    const head = labels.head(g);
    const more = labels.more(g);
    if (g.head) out.set(headId(key), { cell: g.head, data: { id: headId(key), label: head, w: width(head, 11), decoration: 'head', family: g.family, group: key } });
    if (g.tail && g.more) out.set(moreId(key), { cell: g.tail, data: { id: moreId(key), label: more, w: width(more, 12), decoration: 'more', family: g.family, group: key } });
  }
  return out;
}

const sameData = (a: Record<string, unknown>, b: Record<string, unknown>) => a.label === b.label && a.kind === b.kind;
const sameCell = (a: Cell, b: Cell) => a.c === b.c && a.r === b.r;

/** What to add, remove, update and move to turn what was drawn into `next`. */
export function diffModel(prev: GraphModel | null, next: GraphModel, labels: EngineLabels = PLAIN_LABELS): ModelDiff {
  const diff: ModelDiff = { addNodes: [], addEdges: [], removeIds: [], updateNodes: [], moveNodes: [] };
  const before = prev ? drawnNodes(prev, labels) : new Map<string, Drawn>();
  const after = drawnNodes(next, labels);
  const relaid = !prev || prev.view !== next.view;
  for (const id of before.keys()) if (!after.has(id)) diff.removeIds.push(id);
  for (const id of Object.keys(prev?.edges ?? {})) if (!next.edges[id]) diff.removeIds.push(id);
  for (const [id, now] of after) {
    const was = before.get(id);
    if (!was) {
      diff.addNodes.push({ group: 'nodes', data: now.data, position: px(now.cell) });
      continue;
    }
    if (!sameData(was.data, now.data)) diff.updateNodes.push({ id, data: now.data });
    // Within a view a node stays where the person may have dragged it, unless the layout itself moved it.
    if (relaid || !sameCell(was.cell, now.cell)) diff.moveNodes.push({ id, position: px(now.cell) });
  }
  for (const [id, e] of Object.entries(next.edges)) {
    // An edge whose end is not drawn cannot be added; it waits for the next model.
    if (prev?.edges[id] || !next.nodes[e.from] || !next.nodes[e.to]) continue;
    diff.addEdges.push({
      group: 'edges',
      data: {
        id,
        source: e.from,
        target: e.to,
        type: e.type,
        family: familyOf(e.type) ?? 'calls',
        verb: labels.verb(e),
        inferred: e.confidence === 'INFERRED' ? 1 : 0,
      },
    });
  }
  return diff;
}
