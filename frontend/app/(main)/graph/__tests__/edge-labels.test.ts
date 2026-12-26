import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ExplorerGraph } from '@/app/(main)/data-explorer/engine/model';
import { EdgeLabelOverlay } from '../engine/edge-labels';

type Pos = { x: number; y: number; r: number };

/** Two nodes and one edge named "contains": the shape of the graph the overlay reads. */
const graphWith = (label = 'contains', edges = 1) =>
  ({
    size: edges,
    forEachEdge: (cb: (id: string, attrs: { label: string }, s: string, t: string) => void) => {
      for (let i = 0; i < edges; i += 1) cb(`e${i}`, { label }, 'a', 'b');
    },
  }) as unknown as ExplorerGraph;

const COLOURS = { text: '#555', background: '#111' };

function overlay(positions: Record<string, Pos>, scale: () => number, graph = graphWith()) {
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(800);
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(600);
  // jsdom has no canvas: the overlay falls back to a width estimate from the text length.
  const container = document.createElement('div');
  document.body.appendChild(container);
  const o = new EdgeLabelOverlay(container, graph, (id) => positions[id] ?? null, scale, COLOURS);
  const labels = () => [...container.querySelectorAll<HTMLElement>('span')].filter((el) => el.style.display !== 'none');
  return { o, labels, container };
}

afterEach(() => {
  vi.restoreAllMocks();
  document.body.innerHTML = '';
});

describe('edge labels', () => {
  it('are drawn larger as the picture is zoomed in, instead of staying one size beside growing discs', () => {
    let scale = 1;
    const at = () => ({ a: { x: 100 * scale + 200, y: 300, r: 22 * scale }, b: { x: 300 * scale + 200, y: 300, r: 22 * scale } });
    const state = { ...at() };
    const { o, labels } = overlay(state, () => scale);
    o.update();
    const small = parseFloat(labels()[0].style.fontSize);
    scale = 3;
    Object.assign(state, at());
    o.update();
    const large = parseFloat(labels()[0].style.fontSize);
    expect(large).toBeGreaterThan(small * 2);
  });

  it('stay on the part of a long edge that is on screen, when the middle of the edge has left it', () => {
    // The edge runs from far left of the picture to far right: its middle (x = 400) is in view here, so move the picture: the middle is off to the right.
    const { o, labels } = overlay({ a: { x: -2000, y: 300, r: 60 }, b: { x: 3000, y: 300, r: 60 } }, () => 3);
    o.update();
    expect(labels()).toHaveLength(1);
    const x = parseFloat(/translate\(([-\d.]+)px/.exec(labels()[0].style.transform)![1]);
    expect(x).toBeGreaterThan(0);
    expect(x).toBeLessThan(800);

    const off = overlay({ a: { x: 1500, y: 300, r: 60 }, b: { x: 4000, y: 300, r: 60 } }, () => 3);
    off.o.update();
    // The line is wholly beyond the right edge of the picture: nothing to name.
    expect(off.labels()).toHaveLength(0);
  });

  it('turn to read left to right and leave out an edge too short to hold the word', () => {
    const left = overlay({ a: { x: 600, y: 300, r: 22 }, b: { x: 300, y: 320, r: 22 } }, () => 1);
    left.o.update();
    const angle = parseFloat(/rotate\(([-\d.]+)rad\)/.exec(left.labels()[0].style.transform)![1]);
    expect(Math.abs(angle)).toBeLessThan(Math.PI / 2);

    const short = overlay({ a: { x: 100, y: 300, r: 22 }, b: { x: 160, y: 300, r: 22 } }, () => 1);
    short.o.update();
    expect(short.labels()).toHaveLength(0);
  });

  it('go when the picture is zoomed far out, and when there are too many to read', () => {
    const far = overlay({ a: { x: 100, y: 300, r: 6 }, b: { x: 300, y: 300, r: 6 } }, () => 0.3);
    far.o.update();
    expect(far.labels()).toHaveLength(0);

    const many = overlay({ a: { x: 100, y: 300, r: 22 }, b: { x: 400, y: 300, r: 22 } }, () => 1, graphWith('contains', 301));
    many.o.update();
    expect(many.labels()).toHaveLength(0);
  });
});
