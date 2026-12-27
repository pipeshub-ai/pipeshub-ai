// The product's own Sigma, unchanged. It only keeps the instances the explorer creates where a spec can read them.
import Sigma from 'sigma';

export * from 'sigma';

type Point = { x: number; y: number };
type Drawn = { backdropPadding?: number; backdropVisibility?: string };

const live: Sigma[] = [];
let created = 0;

export default class ObservedSigma extends Sigma {
  constructor(...args: ConstructorParameters<typeof Sigma>) {
    super(...args);
    created += 1;
    live.push(this);
  }

  override kill(): void {
    live.splice(live.indexOf(this), 1);
    super.kill();
  }
}

/** The picture on screen; undefined while the table is shown. */
const current = (): Sigma | undefined => live[live.length - 1];

const inPage = (sigma: Sigma, at: Point): Point => {
  const box = sigma.getContainer().getBoundingClientRect();
  return { x: box.left + at.x, y: box.top + at.y };
};

const nodeAt = (sigma: Sigma, id: string): Point | null => {
  const node = sigma.getGraph().hasNode(id) ? sigma.getNodeDisplayData(id) : undefined;
  return node ? inPage(sigma, sigma.framedGraphToViewport({ x: node.x, y: node.y })) : null;
};

/** The halo the explorer draws around the selected node; a node only pointed at gets a narrower one. */
const SELECTED_HALO = 6;

export const picture = {
  /** How many pictures were ever drawn: an empty answer below means nothing while this is 0. */
  created: () => created,
  nodeIds: (): string[] => current()?.getGraph().nodes() ?? [],
  /** The type of each edge drawn. */
  edgeTypes: (): string[] => current()?.getGraph().mapEdges((_id, attrs) => String(attrs.collection)) ?? [],
  selected: (): string[] => {
    const sigma = current();
    return sigma ? sigma.getGraph().filterNodes((id) => {
      const drawn = sigma.getNodeDisplayData(id) as Drawn | undefined;
      return drawn?.backdropVisibility === 'visible' && drawn.backdropPadding === SELECTED_HALO;
    }) : [];
  },
  /** Where a node is drawn, in page pixels. */
  nodePoint: (id: string): Point | null => {
    const sigma = current();
    return sigma ? nodeAt(sigma, id) : null;
  },
  /** A point on the first straight edge of this type, in page pixels. */
  edgePoint: (type: string): (Point & { id: string }) | null => {
    const sigma = current();
    if (!sigma) return null;
    const graph = sigma.getGraph();
    const id = graph.findEdge((_id, attrs, from, to) => attrs.collection === type && from !== to && graph.edges(from, to).length === 1);
    if (!id) return null;
    const [from, to] = graph.extremities(id).map((end) => nodeAt(sigma, end));
    if (!from || !to) return null;
    // Nearer the end with fewer links: there the hub's other links have spread apart.
    const share = graph.degree(graph.source(id)) < graph.degree(graph.target(id)) ? 0.35 : 0.65;
    return { id, x: from.x + (to.x - from.x) * share, y: from.y + (to.y - from.y) * share };
  },
  /** Screen pixels for one unit of the graph: larger is closer. */
  zoom: (): number => {
    const sigma = current();
    if (!sigma) return 0;
    return 1 / Math.abs(sigma.viewportToGraph({ x: 1, y: 0 }).x - sigma.viewportToGraph({ x: 0, y: 0 }).x);
  },
};

declare global {
  interface Window {
    __picture: typeof picture;
  }
}
window.__picture = picture;
