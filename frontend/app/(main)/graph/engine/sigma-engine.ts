import {
  createGraph,
  NODE_SIZE,
  placeAround,
  placeRing,
} from '@/app/(main)/data-explorer/engine/model';
import { Renderer, type Theme } from '@/app/(main)/data-explorer/engine/renderer';
import type { GraphModel } from '../model/graph-model';
import { capModel, type EngineLabels } from './model-diff';
import { familyOf } from '../model/families';
import { drawnKind, FAMILY_COLOUR, nodeColour } from './colours';
import type { GraphNode, NodeId } from '../types';
import { EdgeLabelOverlay } from './edge-labels';
import type { EngineHandlers } from './types';
import type { Quality } from './tiers';

const THEMES: Record<'light' | 'dark', Theme> = {
  light: {
    label: '#1d211c', inside: '#ffffff', ring: '#ffffff', muted: '#e3e6e2', edge: '#a9b0a8', edgeLabel: '#5b6359',
    accent: '#1f8a5f', halo: 'rgba(31, 138, 95, 0.28)', background: '#fbfcfb',
  },
  dark: {
    label: '#eceeec', inside: '#ffffff', ring: '#111311', muted: '#2c312d', edge: '#5d665f', edgeLabel: '#aab3ab',
    accent: '#56c596', halo: 'rgba(86, 197, 150, 0.32)', background: '#111311',
  },
};

function caption(node: GraphNode): string {
  const label = (node.label || '').trim();
  if (label && !/^[0-9a-f-]{32,}$/i.test(label)) return label;
  const kind = (node.kind || node.id.split(':')[0] || 'node').replace(/_/g, ' ');
  return kind.charAt(0).toUpperCase() + kind.slice(1);
}

const kindOf = drawnKind;

/** The picture for both tabs: the data explorer's Sigma canvas (discs, arrows, force layout). `options.labels` words the links. */
export function createSigmaEngine(appearance: 'light' | 'dark', options?: { labels?: EngineLabels }) {
  const graph = createGraph();
  const renderer = new Renderer(graph, THEMES[appearance]);
  let drawnView = 0;
  /** The whole model last given, so a change of cap can redraw. */
  let latest: GraphModel | null = null;
  let hardCap = Infinity;
  let handlers: EngineHandlers | null = null;
  let mounted = false;
  let overlay: EdgeLabelOverlay | null = null;
  let stopOverlay: (() => void) | null = null;

  const sync = (model: GraphModel): { added: string[]; from: string | null } => {
    const wanted = new Set(Object.keys(model.nodes));
    const dropEdges: string[] = [];
    graph.forEachEdge((id) => {
      if (!model.edges[id]) dropEdges.push(id);
    });
    dropEdges.forEach((id) => graph.dropEdge(id));
    const dropNodes: string[] = [];
    graph.forEachNode((id) => {
      if (!wanted.has(id)) dropNodes.push(id);
    });
    dropNodes.forEach((id) => graph.dropNode(id));

    const fresh = Object.values(model.nodes).filter((node) => !graph.hasNode(node.id));
    const added: string[] = [];
    const add = (node: GraphNode, at: { x: number; y: number }) => {
      const kind = kindOf(node);
      graph.addNode(node.id, {
        ...at,
        size: NODE_SIZE,
        label: caption(node),
        color: nodeColour(kind),
        collection: kind,
        kind: 'node',
        find: `${caption(node)} ${node.id} ${kind}`.toLowerCase(),
      });
      added.push(node.id);
    };
    // The first picture has no placed node to grow from. The busiest one sits in the middle
    // and the others go on a ring, the same shape the data explorer uses for a neighbourhood.
    if (graph.order === 0 && fresh.length > 1) {
      const degree = new Map<string, number>();
      for (const edge of Object.values(model.edges)) {
        degree.set(edge.from, (degree.get(edge.from) ?? 0) + 1);
        degree.set(edge.to, (degree.get(edge.to) ?? 0) + 1);
      }
      const hub = [...fresh].sort((a, b) => (degree.get(b.id) ?? 0) - (degree.get(a.id) ?? 0))[0];
      add(hub, { x: 0, y: 0 });
      const rest = fresh.filter((node) => node.id !== hub.id);
      rest.forEach((node, i) => add(node, placeRing(0, 0, i, rest.length, null)));
    }
    const byAnchor = new Map<string, GraphNode[]>();
    const loose: GraphNode[] = [];
    for (const node of fresh) {
      if (graph.hasNode(node.id)) continue;
      const anchor = Object.values(model.edges).reduce<string | null>((found, edge) => {
        if (found) return found;
        if (edge.from === node.id && graph.hasNode(edge.to)) return edge.to;
        if (edge.to === node.id && graph.hasNode(edge.from)) return edge.from;
        return null;
      }, null);
      if (anchor) {
        const group = byAnchor.get(anchor) ?? [];
        group.push(node);
        byAnchor.set(anchor, group);
      } else loose.push(node);
    }
    loose.forEach((node, i) => add(node, placeAround(0, 0, graph.order + i)));
    for (const [anchor, nodes] of byAnchor) {
      const centre = graph.getNodeAttributes(anchor);
      nodes.forEach((node, i) => add(node, placeRing(centre.x, centre.y, i, nodes.length, null)));
    }
    for (const node of Object.values(model.nodes)) {
      if (!graph.hasNode(node.id)) continue;
      graph.mergeNodeAttributes(node.id, { label: caption(node), color: nodeColour(kindOf(node)) });
    }
    for (const edge of Object.values(model.edges)) {
      if (graph.hasEdge(edge.id) || !graph.hasNode(edge.from) || !graph.hasNode(edge.to)) continue;
      graph.addDirectedEdgeWithKey(edge.id, edge.from, edge.to, {
        collection: edge.type,
        size: 1.2,
        // Each kind of link in its own hue; a link that is no code family (the knowledge graph's) keeps the explorer's grey.
        color: familyOf(edge.type) ? FAMILY_COLOUR[appearance][familyOf(edge.type)!] : '',
        label: options?.labels ? options.labels.verb(edge) : edge.type,
        find: edge.type.toLowerCase(),
      });
    }
    graph.forEachNode((id, attrs) => {
      if (attrs.kind !== 'node') return;
      const size = Math.min(NODE_SIZE + Math.log2(1 + graph.degree(id)) * 1.6, NODE_SIZE * 3);
      if (attrs.size !== size) graph.setNodeAttribute(id, 'size', size);
    });
    const from = added.length
      ? Object.values(model.edges).reduce<string | null>((found, edge) => {
          if (found) return found;
          if (added.includes(edge.from) && graph.hasNode(edge.to) && !added.includes(edge.to)) return edge.to;
          if (added.includes(edge.to) && graph.hasNode(edge.from) && !added.includes(edge.from)) return edge.from;
          return null;
        }, null)
      : null;
    return { added, from };
  };

  /** Draws `whole` up to the cap. */
  const draw = (whole: GraphModel): void => {
    const model = capModel(whole, hardCap);
    const { added, from } = sync(model);
    renderer.changed(added, from);
    // A new view (a node opened, the browser's Back) is framed whole, even when it only drops nodes from what was drawn.
    if (model.view !== drawnView) {
      drawnView = model.view;
      renderer.fit();
    }
  };

  return {
    async mount(container, quality: Quality, next: EngineHandlers) {
      handlers = next;
      hardCap = quality.hardCap;
      renderer.mount(container, {
        onSelect: (id) => handlers?.onSelect(id),
        // As in the data explorer, a double click expands a node, or takes back what expanding it brought.
        onToggle: (id) => (handlers?.onToggle ?? handlers?.onExpand)?.(id),
        onSelectEdge: (id) => {
          handlers?.onSelectEdge(id);
        },
        onContextMenu: (id, x, y) => {
          handlers?.onSelect(id);
          handlers?.onContextMenu?.(id, { x, y });
        },
        onHover: (id, x, y) => handlers?.onHover(id, id ? { x, y } : undefined),
        onHoverEdge: (id, x, y) => handlers?.onHoverEdge(id, id ? { x, y } : undefined),
      });
      // Sigma's own edge labels keep one pixel size and drop out when zoomed in; these grow with the discs and follow the visible line.
      renderer.useNativeEdgeLabels(false);
      overlay = new EdgeLabelOverlay(
        container,
        graph,
        (id) => renderer.screenPosition(id),
        () => renderer.zoomScale(),
        { text: THEMES[appearance].edgeLabel, background: THEMES[appearance].background },
      );
      stopOverlay = renderer.onFrame(() => overlay?.update());
      overlay.update();
      mounted = true;
    },
    setModel(whole: GraphModel) {
      if (!mounted) return;
      latest = whole;
      draw(whole);
    },
    setQuality(quality: Quality) {
      if (quality.hardCap === hardCap) return;
      hardCap = quality.hardCap;
      if (latest) draw(latest);
    },
    select(id: NodeId | null) {
      renderer.select(id);
    },
    selectEdge(id: string | null) {
      renderer.selectEdge(id);
    },
    setFocus(_id: NodeId | null) {},
    resize() {},
    graph,
    setFound: (found: { nodes: string[]; edges: string[] } | null) => renderer.setFound(found),
    zoom: (direction: 1 | -1) => renderer.zoom(direction),
    relayout: () => renderer.relayout(),
    screenPosition: (id: NodeId) => renderer.screenPosition(id),
    onFrame: (f: () => void) => renderer.onFrame(f),
    reveal(id?: NodeId) {
      if (id && graph.hasNode(id)) renderer.reveal(id);
      else renderer.fit();
    },
    destroy() {
      mounted = false;
      stopOverlay?.();
      overlay?.destroy();
      overlay = null;
      renderer.destroy();
    },
  };
}
