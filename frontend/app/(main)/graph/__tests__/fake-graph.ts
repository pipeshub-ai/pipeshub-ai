// A small in-memory /api/v1/graph/expand for controller tests: it honours direction, edge types, limit and an
// offset cursor the way the server does, so a test can say what a view asks for and gets.
import type { ExpandRequest, ExpandResponse } from '../types';

export interface Link {
  from: string;
  to: string;
  type?: string;
  confidence?: string;
}

export function fakeExpand(links: Link[]) {
  return async (req: ExpandRequest): Promise<ExpandResponse> => {
    const direction = req.direction ?? 'any';
    const rows: (Required<Pick<Link, 'from' | 'to' | 'type'>> & { anchor: string })[] = [];
    for (const anchor of req.nodeIds) {
      for (const link of links) {
        const type = link.type ?? 'CALLS';
        if (req.edgeTypes?.length && !req.edgeTypes.includes(type)) continue;
        const inbound = link.to === anchor;
        const outbound = link.from === anchor;
        if ((direction !== 'outbound' && inbound) || (direction !== 'inbound' && outbound)) rows.push({ from: link.from, to: link.to, type, anchor });
      }
    }
    const offset = req.cursor ? Number(req.cursor.slice(2)) : 0;
    const limit = req.limit ?? 50;
    const page = rows.slice(offset, offset + limit);
    const more = rows.length > offset + limit;
    const ids = new Set([...req.nodeIds, ...page.flatMap((l) => [l.from, l.to])]);
    return {
      nodes: [...ids].map((id) => ({ id, label: id })),
      edges: page.map((l) => ({ id: `e:${l.from}>${l.to}:${l.type}`, from: l.from, to: l.to, type: l.type })),
      anchors: req.nodeIds.map((id) => {
        // Each anchor's own links in the direction asked: in a batch, A → B is A's outbound link, not B's.
        const touching = rows.filter((l) => l.anchor === id).length;
        // As the server answers: a counted first page says the whole number, up to 1,000; any other page a bound.
        return req.count && !req.cursor
          ? { id, total: Math.min(touching, 1000), atLeast: touching > 1000 }
          : { id, total: Math.min(touching, offset + limit + 1) };
      }),
      page: { truncated: more, incomplete: false, ...(more ? { nextCursor: `o:${offset + limit}` } : {}) },
      graphStatus: 'ready',
    };
  };
}

/** `n` callers of `target`, named `${prefix}0`…, as links. */
export const callers = (target: string, n: number, prefix = 'block:c'): Link[] =>
  Array.from({ length: n }, (_, i) => ({ from: `${prefix}${i}`, to: target }));
