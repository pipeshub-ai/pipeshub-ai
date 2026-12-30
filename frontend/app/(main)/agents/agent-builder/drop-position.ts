import type { Node } from '@xyflow/react';
import type { FlowNodeData } from './types';

const SNAP = 20;
const GAP = 16;
const SEARCH_STEP = 40;
const SEARCH_RADIUS = 1600;

export function snapToFlowGrid(x: number, y: number, grid = SNAP): { x: number; y: number } {
  return {
    x: Math.round(x / grid) * grid,
    y: Math.round(y / grid) * grid,
  };
}

function footprintFromTypeString(t: string): { w: number; h: number } {
  if (t === 'agent-core') return { w: 340, h: 560 };
  if (t.startsWith('toolset-')) return { w: 340, h: 400 };
  if (t.startsWith('mcp-')) return { w: 340, h: 320 };
  if (t.startsWith('tool-group-')) return { w: 276, h: 320 };
  if (t === 'kb-group' || t === 'app-group') return { w: 276, h: 300 };
  return { w: 276, h: 240 };
}

/** Layout footprint in flow coordinates (matches card widths in node components; height is a safe upper bound). */
export function approximateNodeFootprint(data: FlowNodeData): { w: number; h: number } {
  return footprintFromTypeString(data.type ?? '');
}

function rectsOverlap(
  a: { x: number; y: number; w: number; h: number },
  b: { x: number; y: number; w: number; h: number }
): boolean {
  const p = GAP;
  return !(a.x + a.w + p <= b.x || b.x + b.w + p <= a.x || a.y + a.h + p <= b.y || b.y + b.h + p <= a.y);
}

/**
 * Places the top-left of a new node: centered on the pointer, snapped to grid, else at the nearest spot that overlaps no node.
 */
export function resolvePremiumDropPosition(
  flowPointer: { x: number; y: number },
  plannedType: string,
  existingNodes: Node<FlowNodeData>[]
): { x: number; y: number } {
  const dims = footprintFromTypeString(plannedType);
  const x0 = flowPointer.x - dims.w / 2;
  const y0 = flowPointer.y - dims.h / 2;
  const { x, y } = snapToFlowGrid(x0, y0);

  // A card's drawn size once React Flow has measured it: the agent card grows far past any estimate.
  const rects = existingNodes.map((n) => {
    const fp = approximateNodeFootprint(n.data as FlowNodeData);
    return { x: n.position.x, y: n.position.y, w: n.measured?.width ?? fp.w, h: n.measured?.height ?? fp.h };
  });
  const overlaps = (nx: number, ny: number) => rects.some((r) => rectsOverlap({ x: nx, y: ny, w: dims.w, h: dims.h }, r));

  if (!overlaps(x, y)) return { x, y };

  // The free spot nearest the pointer, on the grid, within a screenful or two of it.
  let best: { x: number; y: number } | null = null;
  let bestDistance = Infinity;
  for (let dy = -SEARCH_RADIUS; dy <= SEARCH_RADIUS; dy += SEARCH_STEP) {
    for (let dx = -SEARCH_RADIUS; dx <= SEARCH_RADIUS; dx += SEARCH_STEP) {
      const distance = dx * dx + dy * dy;
      if (distance >= bestDistance || overlaps(x + dx, y + dy)) continue;
      best = { x: x + dx, y: y + dy };
      bestDistance = distance;
    }
  }
  return best ?? { x, y };
}
