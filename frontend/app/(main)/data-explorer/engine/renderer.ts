import Sigma from 'sigma';
import { extremityArrow, layerFill, pathCurved, pathLine, pathLoop, sdfCircle, type FragmentLayer } from 'sigma/rendering';
import FA2Layout from 'graphology-layout-forceatlas2/worker';
import forceAtlas2 from 'graphology-layout-forceatlas2';
import { forceCollide, forceLink, forceManyBody, forceSimulation, forceX, forceY, type Simulation, type SimulationLinkDatum, type SimulationNodeDatum } from 'd3-force';
import { RING, type ExplorerGraph, type NodeAttrs, type EdgeAttrs } from './model';
import { darken } from './palette';

export interface Theme {
  /** Caption beside a node (medium and large views). */
  label: string;
  /** Caption inside a filled node (rich view). */
  inside: string;
  /** The thin outline every node has, and the colour faded nodes take. */
  ring: string;
  muted: string;
  edge: string;
  edgeLabel: string;
  /** The selection: halo, the edges of the selected node and a selected edge. */
  accent: string;
  halo: string;
  /** The canvas colour, behind edge labels so the line breaks around them as in Neo4j. */
  background: string;
}

export interface RendererHandlers {
  onSelect: (id: string | null) => void;
  onSelectEdge: (id: string) => void;
  onExpand: (id: string) => void;
  onContextMenu: (id: string, x: number, y: number) => void;
  /** The node under the pointer (null when it leaves), with where the pointer is in the container. */
  onHover?: (id: string | null, x: number, y: number) => void;
}

/** Sigma draws with WebGL 2 only: without it (no GPU and no software fallback) the page shows the table instead. */
export function hasWebgl2(): boolean {
  if (typeof document === 'undefined') return false;
  try {
    const gl = document.createElement('canvas').getContext('webgl2');
    gl?.getExtension('WEBGL_lose_context')?.loseContext();
    return Boolean(gl);
  } catch {
    return false;
  }
}

/**
 * How the picture is drawn for the number of nodes in it:
 * rich (Neo4j style: large discs with the caption inside, arrows, edge type labels), medium (small discs, captions
 * beside them) and large (points that shrink as the view fills; edges and labels hidden while moving).
 */
export const RICH_VIEW = 160;
export const LARGE_VIEW = 3000;
const RICH_RADIUS = 22;
const CAPTION_CHARS = 7;
/** Up to this many new neighbours spring out of the node they came from; more just appear where they belong. */
const GROW_MAX = 400;
/** Room kept around the graph when the camera fits it, in pixels. */
const FIT_PADDING = 48;
/** Up to this many nodes the camera refits after a change. */
const SMALL_VIEW = 60;
/** How long a layout burst runs. */
const BURST_MS = 1400;

/**
 * Pixels per graph unit at a rich view's natural scale: nodes are RICH_RADIUS px and a neighbour sits about 160 px from the
 * node it came from (model.ts places them SPACING * 3.5 = 35 units out), the proportions Neo4j draws.
 */
const NATURAL_SCALE = 4.6;
/**
 * Edge type labels keep a 12 px font (sigma fixes it); zoomed out past this many times the natural scale they would dwarf
 * the discs, so they go.
 */
const EDGE_LABELS_UNTIL = 1.6;
/** The selected node's neighbours always show their captions, when there are at most this many. */
const FOCUS_LABELS = 40;
/** An expansion that brings at least this many nodes is refitted once it settles. */
const BIG_PAGE = 20;
/** How hard each node is held to where it was while another is dragged (tuned with tools/dragtune.mjs). */
const DRAG_TETHER = 0.1;

type Mode = 'rich' | 'medium' | 'large';

interface Body extends SimulationNodeDatum {
  id: string;
}

/** A 1.5 px outline inside the disc's edge, in the node's `ringColor`: what makes a node read as an object, as in Neo4j. */
function layerRing(): FragmentLayer {
  return {
    name: 'ring',
    uniforms: [],
    attributes: [{ name: 'ringColor', size: 4, type: WebGL2RenderingContext.UNSIGNED_BYTE, normalized: true, source: 'ringColor' }],
    glsl: /* glsl */ `
vec4 layer_ring(vec4 v_ringColor) {
  float w = 1.5 * context.pixelToUV;
  float t = smoothstep(-w - context.aaWidth, -w + context.aaWidth, context.sdf);
  return vec4(v_ringColor.rgb, v_ringColor.a * t);
}
`,
  } as FragmentLayer;
}

function caption(label: string): string {
  return label.length > CAPTION_CHARS ? `${label.slice(0, CAPTION_CHARS - 1)}…` : label;
}

/**
 * Draws the explorer's graph with sigma (WebGL). New neighbours spring out of the node they came from, nothing else moves,
 * the camera glides, and the layout (ForceAtlas2) runs in a worker only when asked. It decides nothing about what to
 * fetch; it reports clicks and draws what the graph holds.
 */
export class Renderer {
  private sigma: Sigma<NodeAttrs, EdgeAttrs> | null = null;
  private layout: FA2Layout<NodeAttrs, EdgeAttrs> | null = null;
  private stopTimer: ReturnType<typeof setTimeout> | null = null;
  private selected: string | null = null;
  private selectedEdge: string | null = null;
  private hovered: string | null = null;
  private hoveredEdge: string | null = null;
  private focus = new Set<string>();
  private reducedMotion = false;
  private mode: Mode = 'rich';
  /** Smaller dots as a large view fills, so 20,000 nodes read as a texture of points rather than one blot. */
  private shrink = 1;
  /** The springs moving nodes now: new neighbours settling in, or a dragged node's neighbours following it. */
  private motion: Simulation<Body, undefined> | null = null;
  /** The node being dragged, held under the pointer. */
  private dragged: Body | null = null;
  /** New neighbours still settling; still free in the next settle, so edge sets read one after another settle together. */
  private settling = new Set<string>();
  /** The camera ratio that fits the whole graph: medium and large views size their nodes relative to it. */
  private fitRatio = 1;
  /** Find in view: the matching nodes and edges stand out and everything else fades; null when nothing is searched. */
  private found: { nodes: Set<string>; edges: Set<string>; ends: Set<string> } | null = null;
  /** Called after every frame sigma draws: overlays tied to a node (the hover card) follow it through drags and zoom. */
  private frameListeners = new Set<() => void>();
  /** Sigma follows window resizes only; this follows the container (a side panel folded or opened). */
  private resizeObserver: ResizeObserver | null = null;
  /** Nodes in view after the last change. */
  private shown = 0;

  constructor(private readonly graph: ExplorerGraph, private theme: Theme) {}

  /**
   * How much smaller (>1) or larger (<1) than their set pixel size nodes, captions and lines are drawn. A rich view works as
   * Neo4j: a node is a fixed size in graph space, so the zoom scales everything together and edge length keeps its proportion
   * to the discs however few nodes there are. A medium view scales with the zoom from its fitted size; a large view only
   * softens the zoom, so 20,000 points stay visible.
   */
  private readonly sizeRatio = (ratio: number): number => {
    if (this.mode === 'rich') return NATURAL_SCALE * this.unitsPerPixel(ratio);
    return this.mode === 'medium' ? ratio / this.fitRatio : Math.sqrt(ratio / this.fitRatio);
  };
  /** Captions inside rich discs scale with them; captions beside medium dots stop growing at 12 px when zoomed in. */
  private readonly labelRatio = (ratio: number): number => {
    if (this.mode === 'large') return 1;
    return this.mode === 'rich' ? this.sizeRatio(ratio) : Math.max(this.sizeRatio(ratio), 10 / 12);
  };

  /** Graph units under one screen pixel at the current camera (proportional to its ratio). */
  private unitsPerPixel(fallbackRatio = 1): number {
    const s = this.sigma;
    if (!s) return fallbackRatio / NATURAL_SCALE;
    const a = s.viewportToGraph({ x: 0, y: 0 });
    const b = s.viewportToGraph({ x: 1, y: 0 });
    const d = Math.hypot(b.x - a.x, b.y - a.y);
    return Number.isFinite(d) && d > 0 ? d : fallbackRatio / NATURAL_SCALE;
  }

  /** The camera ratio at which a rich view is at its natural scale (a node RICH_RADIUS pixels). */
  private naturalRatio(): number {
    const s = this.sigma;
    if (!s) return 1;
    return s.getCamera().ratio / (this.unitsPerPixel() * NATURAL_SCALE);
  }

  mount(container: HTMLElement, handlers: RendererHandlers): void {
    this.reducedMotion = typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    this.sigma = new Sigma<NodeAttrs, EdgeAttrs>(this.graph, container, {
      primitives: {
        nodes: {
          shapes: [sdfCircle()],
          layers: [layerFill(), layerRing()],
          label: {
            font: { family: 'Manrope, Inter, system-ui, sans-serif', weight: '600', size: 10 },
            margin: 4,
            zoomToLabelSizeRatioFunction: this.labelRatio,
          },
        },
        edges: {
          paths: [pathLine(), pathCurved(), pathLoop()],
          extremities: [extremityArrow({ lengthRatio: 4, widthRatio: 3.2, margin: 1 })],
          defaultHead: 'arrow',
          // A label shows only where it fits on its edge (no clipped fragments on short ones).
          label: {
            color: { attribute: 'labelColor', color: '#888888' }, margin: 2, keepUpright: true,
            // The ratio is the edge body over the text width, capped at 1: fade in from 90% to fully fitting.
            minVisibilityThreshold: 0.9, fullVisibilityThreshold: 1,
          },
        },
      },
      settings: {
        renderEdgeLabels: true,
        enableEdgeEvents: true,
        enableNodeDrag: true,
        labelDensity: 1,
        labelGridCellSize: 60,
        labelRenderedSizeThreshold: 4,
        // One graph unit is one pixel at ratio 1, whatever the graph holds, as in Neo4j. Rescaling to the graph's extent
        // would shrink the whole picture whenever a node is dragged or settles past the edge of it.
        autoRescale: false,
        // Sizes are screen pixels, scaled by sizeRatio: graph units would draw a fitted view of 20,000 nodes below a pixel.
        itemSizesReference: 'screen',
        zoomToSizeRatioFunction: this.sizeRatio,
        minCameraRatio: 0.01,
        maxCameraRatio: 50,
        doubleClickZoomingRatio: 1,
        // A right-button drag would turn the camera; here the right button only opens the node menu.
        enableCameraMouseRotation: false,
        allowInvalidContainer: true,
      },
      nodeReducer: (id, data) => this.nodeStyle(id, data as never),
      edgeReducer: (id, data) => this.edgeStyle(id, data as never),
    } as never);
    const s = this.sigma;
    s.on('clickNode', ({ node }) => {
      this.selectedEdge = null;
      handlers.onSelect(node);
    });
    // A double click expands; sigma would otherwise zoom in on it.
    s.on('doubleClickNode', (e) => {
      e.preventSigmaDefault();
      handlers.onExpand(e.node);
    });
    s.on('clickEdge', ({ edge }) => {
      if (edge.endsWith(':edge')) return;      // the tie of a group to its anchor carries nothing
      this.selectEdge(edge);
      handlers.onSelectEdge(edge);
    });
    s.on('clickStage', () => {
      this.selectedEdge = null;
      handlers.onSelect(null);
    });
    s.on('rightClickNode', ({ node, event }) => {
      event.original.preventDefault();
      handlers.onContextMenu(node, event.x, event.y);
    });
    s.on('enterNode', ({ node, event }) => {
      this.setHovered(node);
      handlers.onHover?.(node, event.x, event.y);
    });
    s.on('leaveNode', () => {
      this.setHovered(null);
      handlers.onHover?.(null, 0, 0);
    });
    s.on('enterEdge', ({ edge }) => this.setHoveredEdge(edge));
    s.on('leaveEdge', () => this.setHoveredEdge(null));
    // Only the left button drags a node. The drag starts on the first move, whose `button` is -1 (no button changed), so
    // read the held buttons instead; a touch has none and drags.
    s.on('nodeDragStart', (e) => {
      const buttons = (e.event as unknown as { original?: { buttons?: number } }).original?.buttons;
      if (buttons !== undefined && (buttons & 1) === 0) e.preventSigmaDefault();
      else this.startDrag(e.node);
    });
    s.on('nodeDrag', ({ node }) => this.dragTo(node));
    s.on('nodeDragEnd', ({ node }) => {
      this.graph.mergeNodeAttributes(node, { pinned: true, fixed: true });
      this.endDrag();
    });
    s.getCamera().on('updated', () => this.edgeLabelsForZoom());
    s.on('afterRender', () => this.frameListeners.forEach((f) => f()));
    if (typeof ResizeObserver !== 'undefined') {
      this.resizeObserver = new ResizeObserver(() => {
        this.sigma?.resize();
        this.sigma?.refresh({ skipIndexation: true } as never);
      });
      this.resizeObserver.observe(container);
    }
    this.applyScale();
  }

  destroy(): void {
    this.frameListeners.clear();
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    this.stopMotion();
    this.stopLayout();
    this.layout?.kill();
    this.layout = null;
    this.sigma?.kill();
    this.sigma = null;
  }

  setTheme(theme: Theme): void {
    this.theme = theme;
    this.sigma?.refresh({ skipIndexation: true } as never);
  }

  select(id: string | null): void {
    this.selected = id;
    if (id) this.selectedEdge = null;
    this.recomputeFocus();
  }

  /** Highlights the matches of a find in view (null clears it). */
  setFound(found: { nodes: string[]; edges: string[] } | null): void {
    // The two ends of a matching edge stay as they are (not faded, not ringed), so it shows what it connects.
    const ends = new Set(found?.edges.flatMap((e) => (this.graph.hasEdge(e) ? this.graph.extremities(e) : [])) ?? []);
    this.found = found ? { nodes: new Set(found.nodes), edges: new Set(found.edges), ends } : null;
    this.sigma?.refresh({ skipIndexation: true } as never);
  }

  selectEdge(id: string | null): void {
    this.selectedEdge = id && this.graph.hasEdge(id) ? id : null;
    if (this.selectedEdge) this.selected = null;
    this.recomputeFocus();
  }

  /**
   * Recompute after the graph changed: new scale settings and styles. Nodes that came from expanding `from` spring out of
   * it; nothing else moves, so the picture the person was reading stays where it was.
   */
  changed(moving: string[] = [], from: string | null = null): void {
    this.applyScale();
    if (this.selectedEdge && !this.graph.hasEdge(this.selectedEdge)) this.selectedEdge = null;
    this.recomputeFocus();
    const first = this.shown === 0 && this.graph.order > 0;
    this.shown = this.graph.order;
    const spring = moving.length > 0 && moving.length <= GROW_MAX && from !== null && this.graph.hasNode(from)
      && !this.reducedMotion && !this.dragged && this.mode !== 'large';
    if (spring) this.spring(moving, from);
    else this.sigma?.refresh();
    // The first nodes and every search page are fitted (a search is "show me these"); a small view is refitted after an
    // expansion (once settled), so what was just loaded is on screen; a large one keeps the camera the person set.
    const searched = moving.length > 0 && from === null;
    if (first || searched || (!spring && moving.length && this.graph.order <= SMALL_VIEW)) this.fit();
  }

  /**
   * New neighbours come out of the node they were reached from and spring into place, as in Neo4j: edges pull them to a
   * ring's distance and nodes push each other apart. Everything already in view holds still (it pushes, it is not pushed).
   */
  private spring(ids: string[], from: string): void {
    this.stopMotion();
    const origin = this.graph.getNodeAttributes(from);
    for (const id of ids) {
      if (!this.graph.hasNode(id)) continue;
      const a = this.graph.getNodeAttributes(id);
      // Start just out of the anchor, towards where the model placed it, so a fan keeps its side.
      this.graph.mergeNodeAttributes(id, { x: origin.x + (a.x - origin.x) * 0.15, y: origin.y + (a.y - origin.y) * 0.15 });
      if (!a.pinned) this.settling.add(id);
    }
    const bodies = this.bodies((id) => this.settling.has(id));
    const links: SimulationLinkDatum<Body>[] = [];
    this.graph.forEachEdge((_e, _a, source, target) => {
      if (source !== target && (this.settling.has(source) || this.settling.has(target))) links.push({ source, target });
    });
    const sim = forceSimulation<Body>([...bodies.values()])
      .force('link', forceLink<Body, SimulationLinkDatum<Body>>(links).id((b) => b.id).distance(RING))
      .force('charge', forceManyBody<Body>().strength(-60).distanceMax(RING * 3))
      .force('collide', forceCollide<Body>(this.discRadius()))
      .velocityDecay(0.4)
      .alphaDecay(0.045);
    this.run(sim, bodies, () => {
      this.settling.clear();
      // A small view, or a page of many new nodes (a hub's neighbours), is refitted so all of it is on screen.
      if (this.graph.order <= SMALL_VIEW || ids.length >= BIG_PAGE) this.fit();
    });
  }

  /** Every node as a body for the springs; the ones `free` does not pick hold still. */
  private bodies(free: (id: string, a: NodeAttrs) => boolean): Map<string, Body> {
    const bodies = new Map<string, Body>();
    this.graph.forEachNode((id, a) => {
      bodies.set(id, free(id, a) ? { id, x: a.x, y: a.y } : { id, x: a.x, y: a.y, fx: a.x, fy: a.y });
    });
    return bodies;
  }

  /** Runs springs, copying the free bodies' places into the graph on every tick. */
  private run(sim: Simulation<Body, undefined>, bodies: Map<string, Body>, done?: () => void): void {
    sim.on('tick', () => {
      this.graph.updateEachNodeAttributes((id, a) => {
        const b = bodies.get(id);
        return b && b.fx == null && b.x !== undefined && b.y !== undefined ? { ...a, x: b.x, y: b.y } : a;
      }, { attributes: ['x', 'y'] });
    });
    sim.on('end', () => {
      if (this.motion !== sim) return;
      this.motion = null;
      // A full refresh re-indexes the moved nodes for clicks and drags; the per-tick position updates do not.
      this.sigma?.refresh();
      done?.();
    });
    this.motion = sim;
  }

  private stopMotion(): void {
    this.motion?.stop();
    this.motion = null;
    this.dragged = null;
  }

  /** A node's disc in graph units, plus a little air. */
  private discRadius(): number {
    return this.graphLength(this.mode === 'rich' ? RICH_RADIUS * 1.2 : 9);
  }

  /** Graph units spanned by `px` screen pixels of a node drawn at the fitted view, at the current zoom. */
  private graphLength(px: number): number {
    const s = this.sigma;
    if (!s) return 0;
    const a = s.viewportToGraph({ x: 0, y: 0 });
    const b = s.viewportToGraph({ x: 1, y: 0 });
    return (px / this.sizeRatio(s.getCamera().ratio)) * Math.hypot(b.x - a.x, b.y - a.y);
  }

  /**
   * Dragging a node pulls its neighbours part of the way and theirs less, as in Neo4j: every edge is a spring at its
   * current length, and every other node is tethered to where it was, so the pull fades with distance instead of the
   * whole graph sliding along. Measured on Neo4j Browser 5.26 (a leaf dragged 433 px): its neighbour moved about 35%,
   * the neighbour's other leaves 8 to 28%; DRAG_TETHER gives 39% and 7 to 28%. Nodes placed by hand stay where they were
   * put. A large view moves only the dragged node.
   */
  private startDrag(node: string): void {
    this.stopMotion();
    this.settling.clear();
    if (this.mode === 'large' || this.reducedMotion || !this.sigma) return;
    const radius = this.discRadius();
    const bodies = this.bodies((id, a) => id !== node && !a.pinned);
    const home = new Map([...bodies].map(([id, b]) => [id, { x: b.x ?? 0, y: b.y ?? 0 }]));
    const links: (SimulationLinkDatum<Body> & { rest: number })[] = [];
    this.graph.forEachEdge((_e, _a, source, target, s, t) => {
      if (source !== target) links.push({ source, target, rest: Math.max(Math.hypot(s.x - t.x, s.y - t.y), radius * 2.2) });
    });
    const sim = forceSimulation<Body>([...bodies.values()])
      .force('link', forceLink<Body, SimulationLinkDatum<Body> & { rest: number }>(links).id((b) => b.id).distance((l) => l.rest))
      .force('collide', forceCollide<Body>(radius))
      .force('homeX', forceX<Body>((b) => home.get(b.id)?.x ?? 0).strength(DRAG_TETHER))
      .force('homeY', forceY<Body>((b) => home.get(b.id)?.y ?? 0).strength(DRAG_TETHER))
      .velocityDecay(0.35)
      .alphaTarget(0.3);
    this.run(sim, bodies);
    this.dragged = bodies.get(node) ?? null;
  }

  private dragTo(node: string): void {
    const d = this.dragged;
    if (!d || d.id !== node || !this.graph.hasNode(node)) return;
    const { x, y } = this.graph.getNodeAttributes(node);
    d.fx = x;
    d.fy = y;
    this.motion?.alphaTarget(0.3).restart();
  }

  /** On release the springs cool in about a second; nothing moves after that. */
  private endDrag(): void {
    this.dragged = null;
    this.motion?.alphaTarget(0).alphaDecay(0.08);
  }

  /** Edge type labels scale with the zoom; zoomed far out they are unreadable specks, so they go. */
  private edgeLabelsForZoom(): void {
    const s = this.sigma;
    if (!s) return;
    const show = this.mode === 'rich' && s.getCamera().ratio < EDGE_LABELS_UNTIL * this.naturalRatio();
    if (s.getSetting('renderEdgeLabels') !== show) s.setSetting('renderEdgeLabels', show);
  }

  /** Lays out everything from scratch (pinned nodes stay), for when the picture became a tangle. */
  relayout(): void {
    const ids: string[] = [];
    this.graph.forEachNode((id, a) => {
      if (!a.pinned) ids.push(id);
    });
    this.settle(ids, BURST_MS * 2);
  }

  /** Everything in view; a rich view is never blown up past its natural scale (a few nodes would fill the screen). */
  fit(): void {
    const s = this.sigma;
    const view = this.extentView();
    if (!s || !view) return;
    const ratio = this.mode === 'rich' ? Math.max(view.ratio, this.naturalRatio()) : view.ratio;
    const centre = s.viewportToFramedGraph(s.graphToViewport(view.centre));
    void s.getCamera().animate({ x: centre.x, y: centre.y, ratio, angle: 0 }, { duration: this.reducedMotion ? 0 : 500 });
  }

  /** The camera ratio and centre (graph units) that show every node, with FIT_PADDING around them. */
  private extentView(): { ratio: number; centre: { x: number; y: number } } | null {
    const s = this.sigma;
    if (!s || this.graph.order === 0) return null;
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    this.graph.forEachNode((_id, a) => {
      minX = Math.min(minX, a.x);
      maxX = Math.max(maxX, a.x);
      minY = Math.min(minY, a.y);
      maxY = Math.max(maxY, a.y);
    });
    const { width, height } = s.getDimensions();
    const unitsPerPxAt1 = this.unitsPerPixel() / s.getCamera().ratio;
    const ratio = Math.max(
      (maxX - minX) / (unitsPerPxAt1 * Math.max(width - 2 * FIT_PADDING, 40)),
      (maxY - minY) / (unitsPerPxAt1 * Math.max(height - 2 * FIT_PADDING, 40)),
      0.05,
    );
    return { ratio, centre: { x: (minX + maxX) / 2, y: (minY + maxY) / 2 } };
  }

  reveal(id: string): void {
    const s = this.sigma;
    if (!s || !this.graph.hasNode(id)) return;
    const pos = s.getNodeDisplayData(id);
    if (!pos) return;
    const close = this.mode === 'rich' ? this.naturalRatio() : this.fitRatio * 0.6;
    s.getCamera().animate({ x: pos.x, y: pos.y, ratio: Math.min(s.getCamera().ratio, close) }, { duration: this.reducedMotion ? 0 : 450 });
  }

  zoom(direction: 1 | -1): void {
    const camera = this.sigma?.getCamera();
    if (!camera) return;
    void (direction > 0 ? camera.zoomIn({ duration: 200 }) : camera.zoomOut({ duration: 200 }));
  }

  /** Runs `f` after every drawn frame until the returned function is called. */
  onFrame(f: () => void): () => void {
    this.frameListeners.add(f);
    return () => this.frameListeners.delete(f);
  }

  /** Where a node is drawn now, in pixels from the container's top left, with its drawn radius; null when not drawn. */
  screenPosition(id: string): { x: number; y: number; r: number } | null {
    const s = this.sigma;
    if (!s || !this.graph.hasNode(id)) return null;
    const d = s.getNodeDisplayData(id);
    if (!d) return null;
    const at = s.framedGraphToViewport({ x: d.x, y: d.y });
    return { x: at.x, y: at.y, r: d.size / this.sizeRatio(s.getCamera().ratio) };
  }

  layoutRunning(): boolean {
    return Boolean(this.layout?.isRunning());
  }

  /** Hovering only rings the node (as in Neo4j); the picture around it does not change. */
  private setHovered(id: string | null): void {
    this.hovered = id;
    this.sigma?.refresh({ skipIndexation: true } as never);
  }

  private setHoveredEdge(id: string | null): void {
    this.hoveredEdge = id;
    this.sigma?.refresh({ skipIndexation: true } as never);
  }

  /**
   * The selected node and its neighbours, or a selected edge and its two ends: their captions always show, and in a large
   * view everything else fades (among thousands of points the selection is otherwise lost). Smaller views fade nothing.
   */
  private recomputeFocus(): void {
    const centre = this.selected;
    this.focus = new Set();
    if (centre && this.graph.hasNode(centre)) {
      this.focus.add(centre);
      this.graph.forEachNeighbor(centre, (n) => this.focus.add(n));
    } else if (this.selectedEdge && this.graph.hasEdge(this.selectedEdge)) {
      for (const end of this.graph.extremities(this.selectedEdge)) this.focus.add(end);
    }
    this.sigma?.refresh({ skipIndexation: true } as never);
  }

  private nodeStyle(id: string, data: NodeAttrs): Record<string, unknown> {
    const t = this.theme;
    const group = data.kind === 'group';
    const match = this.found?.nodes.has(id) ?? false;
    const faded = this.found ? !match && id !== this.selected && !this.found.ends.has(id) : this.mode === 'large' && this.focus.size > 0 && !this.focus.has(id);
    const out: Record<string, unknown> = { ...data, ringColor: darken(data.color), labelColor: t.label, labelPosition: 'right' };
    if (this.mode === 'rich') {
      out.size = group ? RICH_RADIUS * 0.8 : Math.min(RICH_RADIUS + Math.log2(1 + this.graph.degree(id)) * 1.5, RICH_RADIUS * 1.6);
      if (!group) {
        out.label = caption(data.label);
        out.labelPosition = 'over';
        out.labelSize = 9;          // Manrope is wide: at 10 px a 7-character caption brushes the disc's edge
        out.labelColor = t.inside;
        out.labelVisibility = 'visible';
      }
    } else {
      out.size = (data.size ?? 5) * this.shrink;
    }
    if (group) {
      out.color = t.muted;
      out.labelColor = t.label;
      out.labelVisibility = 'visible';
    }
    if (data.missing) out.ringColor = t.accent;
    if (faded) {
      out.color = t.muted;
      out.ringColor = t.muted;
      out.label = '';
      out.zIndex = 0;
    } else if (match) {
      // A soft ring, lighter than the selection's halo: the current match is selected and gets the full one.
      Object.assign(out, {
        ringColor: t.accent, zIndex: 1, labelVisibility: 'visible',
        backdropVisibility: 'visible', backdropColor: t.halo, backdropPadding: 3, backdropShadowColor: t.halo, backdropShadowBlur: 4,
      });
    } else if (this.focus.has(id)) {
      out.zIndex = 1;
      // A hub's hundreds of neighbours would print over each other; past a few dozen the label grid decides.
      if (this.focus.size <= FOCUS_LABELS) out.labelVisibility = 'visible';
    }
    if (id === this.selected || id === this.hovered) {
      out.backdropVisibility = 'visible';
      out.backdropColor = t.halo;
      out.backdropPadding = id === this.selected ? 6 : 3;
      out.backdropShadowColor = t.halo;
      out.backdropShadowBlur = id === this.selected ? 14 : 6;
      out.zIndex = 2;
      out.labelVisibility = 'visible';
      if (this.mode !== 'rich') out.size = Math.max((out.size as number) * 1.35, 7);
    }
    return out;
  }

  private edgeStyle(id: string, data: EdgeAttrs): Record<string, unknown> {
    const t = this.theme;
    const [from, to] = this.graph.extremities(id);
    const centre = this.selected;
    const match = this.found?.edges.has(id) ?? false;
    // While a find is on, only matching edges stand out; the selected node's other edges fade with the rest.
    const touches = !this.found && centre !== null && (from === centre || to === centre);
    const chosen = id === this.selectedEdge;
    const hovered = id === this.hoveredEdge;
    const faded = this.found ? !match && !chosen : this.mode === 'large' && this.focus.size > 0 && !touches && !chosen;
    const rich = this.mode === 'rich';
    const out: Record<string, unknown> = {
      ...data,
      color: t.edge,
      size: rich ? 1.6 : 1,
      label: rich && (touches || chosen || hovered || this.graph.size <= 60) ? data.label : '',
      labelColor: t.edgeLabel,
      labelPosition: 'over',
      labelBackgroundColor: t.background,
      labelBackgroundPadding: 3,
      zIndex: 0,
    };
    // Two edges between the same pair bend apart instead of drawing over each other.
    if (from === to) out.path = 'loop';
    else if (this.graph.edges(from, to).length + this.graph.edges(to, from).length > 1) out.path = 'curved';
    if (faded) Object.assign(out, { color: t.muted, size: rich ? 1 : 0.5, label: '' });
    if (touches) Object.assign(out, { color: t.accent, size: rich ? 2.2 : 1.6, labelColor: t.accent, zIndex: 1 });
    if (match) Object.assign(out, { color: t.accent, size: rich ? 2.6 : 1.8, label: data.label, labelColor: t.accent, zIndex: 2 });
    if (hovered) Object.assign(out, { size: (out.size as number) + 1, label: data.label, zIndex: 2 });
    if (chosen) Object.assign(out, { color: t.accent, size: rich ? 3.5 : 2.5, label: data.label, labelColor: t.accent, zIndex: 3 });
    return out;
  }

  private applyScale(): void {
    const s = this.sigma;
    if (!s) return;
    const n = this.graph.order;
    this.mode = n <= RICH_VIEW ? 'rich' : n <= LARGE_VIEW ? 'medium' : 'large';
    const large = this.mode === 'large';
    this.shrink = large ? Math.max(0.35, Math.sqrt(LARGE_VIEW / n)) : 1;
    this.fitRatio = this.extentView()?.ratio ?? 1;
    s.setSetting('hideEdgesOnMove', large);
    s.setSetting('hideLabelsOnMove', large);
    s.setSetting('labelDensity', large ? 0.25 : this.mode === 'medium' ? 0.5 : 1);
    // A caption is hidden once its node is drawn smaller than this (in pixels): inside a rich disc that is a 4 px font.
    s.setSetting('labelRenderedSizeThreshold', this.mode === 'rich' ? 9 : 3);
    this.edgeLabelsForZoom();
  }

  /** Runs ForceAtlas2 with every node but `moving` held fixed, for a short burst; dragged (pinned) nodes never move. */
  private settle(moving: string[], ms = BURST_MS): void {
    if (this.graph.order < 2) {
      this.sigma?.refresh();
      return;
    }
    const keep = new Set(moving);
    this.graph.forEachNode((id, a) => this.graph.setNodeAttribute(id, 'fixed', Boolean(a.pinned) || !keep.has(id)));
    this.stopLayout();
    if (!this.layout) {
      const settings = forceAtlas2.inferSettings(this.graph);
      this.layout = new FA2Layout<NodeAttrs, EdgeAttrs>(this.graph, {
        settings: { ...settings, barnesHutOptimize: this.graph.order > 500, adjustSizes: false, slowDown: 6 },
      });
    }
    this.layout.start();
    this.stopTimer = setTimeout(() => this.stopLayout(), this.reducedMotion ? 300 : ms);
  }

  private stopLayout(): void {
    if (this.stopTimer) clearTimeout(this.stopTimer);
    this.stopTimer = null;
    if (this.layout?.isRunning()) this.layout.stop();
    // The worker reads `fixed` on start only; clear it so the next burst decides again.
    this.graph.forEachNode((id, a) => {
      if (a.fixed && !a.pinned) this.graph.setNodeAttribute(id, 'fixed', false);
    });
    this.sigma?.refresh();
  }
}
