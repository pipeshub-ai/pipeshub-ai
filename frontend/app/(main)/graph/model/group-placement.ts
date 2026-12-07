// Where an anchor's link groups go. Each group is a block in a column next to its anchor: a heading cell, one cell
// per neighbour, and a "more" cell when the server has more. The view's centre keeps what points at it on its left
// and what it points at on its right; any other anchor puts all its groups one column further out on its own side,
// so expanding a caller never draws over the centre's callees.
//
// A layout depends only on the data (the groups' order is fixed by side and family, members keep arrival order),
// so the same answer gives the same picture. A block that would overlap anything already placed slides down or up
// to the nearest free rows.

import { FAMILIES, SIDES, type Family, type Side } from './families';
import { cellKey, type Cell } from './placement';
import type { NodeId } from '../types';

export interface Group {
  anchor: NodeId;
  side: Side;
  family: Family;
  /** The far ends of the group's links, in the order they arrived. */
  members: NodeId[];
  /** The server's count: exact when `exact`, otherwise a lower bound. */
  total: number;
  exact: boolean;
  /** The count came from a counted read (the true number up to 1,000), so later pages do not change it. */
  counted?: boolean;
  /** Continues this group's read, with the anchors the read was made for. Absent when there is no more. */
  more?: { cursor: string; anchors: NodeId[]; types?: string[]; includeTests?: boolean };
  /** The heading's cell and the "more" cell, once laid out. */
  head?: Cell;
  tail?: Cell;
  /** Members this group gave a cell to (a member already drawn elsewhere keeps its place). */
  owns: NodeId[];
}

export const groupKey = (anchor: NodeId, side: Side, family: Family): string => `${anchor}|${side}|${family}`;

const ORDER = (g: Group): number => SIDES.indexOf(g.side) * FAMILIES.length + FAMILIES.indexOf(g.family);

/** One block per group: heading, the members it places, and a tail when there is more. */
const blockHeight = (g: Group, placeable: NodeId[]): number => 1 + placeable.length + (g.more ? 1 : 0);

/** How far the search for free rows goes before it gives up and overlaps (never reached in practice). */
const MAX_NUDGE = 400;

/**
 * Lay out `anchor`'s groups again. Cells the anchor's groups held before are given back first, so a group that grew
 * is re-centred instead of spilling over its neighbour block. Returns new positions and groups; the inputs are not
 * changed.
 */
export function layoutAnchorGroups(
  positions: Record<NodeId, Cell>,
  groups: Record<string, Group>,
  anchor: NodeId,
  centre: NodeId | null,
): { positions: Record<NodeId, Cell>; groups: Record<string, Group> } {
  const at = positions[anchor];
  if (!at) return { positions, groups };
  const mine = Object.entries(groups)
    .filter(([, g]) => g.anchor === anchor)
    .sort(([, a], [, b]) => ORDER(a) - ORDER(b));
  if (mine.length === 0) return { positions, groups };

  const nextPositions = { ...positions };
  const nextGroups = { ...groups };
  const released = new Set(mine.flatMap(([, g]) => g.owns));
  for (const id of released) delete nextPositions[id];

  const occupied = new Set<string>(Object.values(nextPositions).map(cellKey));
  for (const g of Object.values(groups)) {
    if (g.anchor === anchor) continue;
    if (g.head) occupied.add(cellKey(g.head));
    if (g.tail) occupied.add(cellKey(g.tail));
  }

  // The centre splits its groups by side; anything else stacks them all one column out, away from the centre.
  const centreCell = centre ? nextPositions[centre] : undefined;
  const outward = centreCell && at.c < centreCell.c ? -1 : 1;
  const columns = new Map<number, [string, Group][]>();
  for (const entry of mine) {
    const step = anchor === centre ? (entry[1].side === 'in' ? -1 : 1) : outward;
    const list = columns.get(step) ?? [];
    list.push(entry);
    columns.set(step, list);
  }

  for (const [step, blocks] of [...columns.entries()].sort(([a], [b]) => a - b)) {
    const c = at.c + step;
    // A member drawn elsewhere (another group, the centre itself) is linked to, not drawn twice.
    const placeable = blocks.map(([, g]) => g.members.filter((id) => !nextPositions[id]));
    // Two members of different groups can be one node (it both calls and inherits): the first group places it.
    const claimed = new Set<NodeId>();
    const own = placeable.map((ids) =>
      ids.filter((id) => {
        if (claimed.has(id)) return false;
        claimed.add(id);
        return true;
      }),
    );
    const height = blocks.reduce((sum, [, g], i) => sum + blockHeight(g, own[i]), 0) + (blocks.length - 1);
    const start = freeStart(occupied, c, at.r - Math.floor((height - 1) / 2), height);
    let r = start;
    blocks.forEach(([key, g], i) => {
      const head = { c, r: r++ };
      const owns: NodeId[] = [];
      for (const id of own[i]) {
        nextPositions[id] = { c, r: r++ };
        owns.push(id);
      }
      const tail = g.more ? { c, r: r++ } : undefined;
      r += 1; // a blank row between blocks
      for (const cell of [head, ...owns.map((id) => nextPositions[id]), ...(tail ? [tail] : [])]) occupied.add(cellKey(cell));
      nextGroups[key] = { ...g, head, tail, owns };
    });
  }
  return { positions: nextPositions, groups: nextGroups };
}

/** The first row near `wanted` from which `height` cells down column `c` are all free. */
function freeStart(occupied: Set<string>, c: number, wanted: number, height: number): number {
  const fits = (r0: number) => {
    for (let r = r0; r < r0 + height; r++) if (occupied.has(cellKey({ c, r }))) return false;
    return true;
  };
  for (let step = 0; step <= MAX_NUDGE; step++) {
    if (fits(wanted + step)) return wanted + step;
    if (step && fits(wanted - step)) return wanted - step;
  }
  // Nothing free nearby (a neighbour holds a group of hundreds): go on down the column, which ends somewhere.
  let r = wanted + MAX_NUDGE + 1;
  while (!fits(r)) r++;
  return r;
}
