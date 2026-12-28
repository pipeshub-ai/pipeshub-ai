import type { MultiDirectedGraph } from 'graphology';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createSigmaEngine } from '../engine/sigma-engine';
import type { EngineHandlers } from '../engine/types';
import { DEGRADED_HARD_CAP, HARD_CAP, type Quality } from '../engine/tiers';
import type { GraphModel } from '../model/graph-model';

const drawn = vi.hoisted(() => ({ graph: null as unknown }));

// Sigma draws with WebGL, which jsdom does not have. The graph it is given is the picture.
vi.mock('@/app/(main)/data-explorer/engine/renderer', () => ({
  Renderer: class {
    constructor(graph: unknown) {
      drawn.graph = graph;
      return new Proxy(this, { get: (own, name) => Reflect.get(own, name) ?? (() => undefined) });
    }
  },
}));
vi.mock('../engine/edge-labels', () => ({
  EdgeLabelOverlay: class {
    constructor() {
      return new Proxy(this, { get: () => () => undefined });
    }
  },
}));

/** A hub with `count - 1` neighbours, in the order they were read. */
function star(count: number): GraphModel {
  const ids = Array.from({ length: count }, (_, i) => `block:n${i}`);
  return {
    view: 1,
    nodes: Object.fromEntries(ids.map((id) => [id, { id, kind: 'function', label: id }])),
    edges: Object.fromEntries(ids.slice(1).map((id) => [`e:${id}`, { id: `e:${id}`, from: ids[0], to: id, type: 'CALLS' }])),
    positions: {}, expanded: {}, groups: {}, centre: ids[0], incomplete: false, status: 'ready',
  };
}
const quality = (hardCap: number) => ({ hardCap }) as Quality;
const nodes = () => (drawn.graph as MultiDirectedGraph).nodes();

describe('the picture stops at the cap of its quality', () => {
  let engine: ReturnType<typeof createSigmaEngine>;
  beforeEach(async () => {
    engine = createSigmaEngine('light');
    await engine.mount(document.createElement('div'), quality(HARD_CAP), {} as EngineHandlers);
  });

  it('draws a view up to the cap whole, and only the first nodes of a larger one', () => {
    engine.setModel(star(HARD_CAP));
    expect(nodes()).toHaveLength(HARD_CAP);
    engine.setModel(star(HARD_CAP + 300));
    expect(nodes().sort()).toEqual(Object.keys(star(HARD_CAP).nodes).sort());
  });

  it('redraws the view it has when the cap changes, down and up again', () => {
    engine.setModel(star(HARD_CAP + 300));
    engine.setQuality(quality(DEGRADED_HARD_CAP));
    expect(nodes()).toHaveLength(DEGRADED_HARD_CAP);
    engine.setQuality(quality(HARD_CAP));
    expect(nodes()).toHaveLength(HARD_CAP);
  });
});
