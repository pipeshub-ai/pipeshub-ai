import type { Core, StylesheetJson } from 'cytoscape';
import { FAMILIES } from '../model/families';
import type { GraphModel } from '../model/graph-model';
import { DEFAULT_COLOUR, FAMILY_COLOUR, KIND_COLOUR, KIND_FILL } from './colours';
import { capModel, diffModel, PLAIN_LABELS, type EngineLabels } from './model-diff';
import type { Quality } from './tiers';
import type { EngineHandlers, GraphEngine } from './types';

// A node is a pill with its name inside, filled by kind and edged in the kind's colour; a link is coloured by its
// family, and dashed when it was inferred by name. Colour is never the only cue: the hover card, the details panel
// and the table all name the kind and the link in words.

export interface EngineTheme {
  /** Label colour and the halo behind it, so a line never strikes through a name. */
  text: string;
  background: string;
  dark: boolean;
}

const LIGHT: EngineTheme = { text: '#1c2220', background: '#ffffff', dark: false };

/** The explorer's colours from the page's own theme (Radix variables), with light defaults. */
export function readTheme(el: Element | null): EngineTheme {
  if (!el || typeof getComputedStyle !== 'function') return LIGHT;
  const css = getComputedStyle(el);
  const pick = (name: string, fallback: string) => css.getPropertyValue(name).trim() || fallback;
  const dark = css.colorScheme === 'dark' || Boolean(el.closest?.('.dark, .dark-theme'));
  return { text: pick('--gray-12', dark ? '#edeef0' : LIGHT.text), background: pick('--color-background', dark ? '#111113' : LIGHT.background), dark };
}

export function buildStyle(theme: EngineTheme = LIGHT): StylesheetJson {
  const mode = theme.dark ? 'dark' : 'light';
  const fill = KIND_FILL[mode];
  const line = FAMILY_COLOUR[mode];
  const muted = theme.dark ? '#b0b4ba' : '#60646c';
  return [
    {
      selector: 'node',
      style: {
        shape: 'round-rectangle',
        label: 'data(label)',
        width: 'data(w)',
        height: 16,
        padding: '7px',
        'font-size': 12,
        'font-weight': 500,
        'text-valign': 'center',
        'text-halign': 'center',
        'background-color': fill.other,
        'border-width': 1,
        'border-color': DEFAULT_COLOUR,
        'min-zoomed-font-size': 7,
        color: theme.text,
        // Cytoscape's default grey disc under a grabbed node is noise on top of the texture.
        'overlay-opacity': 0,
      },
    },
    ...Object.entries(KIND_COLOUR).map(([kind, colour]) => ({
      selector: `node[kind = "${kind}"]`,
      style: { 'border-color': colour },
    })),
    { selector: 'node[kind = "class"], node[kind = "interface"]', style: { 'background-color': fill.type } },
    { selector: 'node[kind = "function"], node[kind = "method"]', style: { 'background-color': fill.callable } },
    // Applied while the view moves when labels are hidden in motion (Cytoscape 3.34 types
    // `hideLabelsOnViewport` but does not implement it, so the class does the work).
    { selector: 'node.moving', style: { label: '' } },
    { selector: 'node.focus', style: { 'border-width': 3, 'border-color': theme.text, 'font-weight': 'bold', 'font-size': 14, height: 20, width: 'data(wf)' } },
    { selector: 'node:selected', style: { 'border-width': 3, 'border-color': '#a86f00' } },
    // A group's heading is words on the canvas, not a thing to click; its "more" row is a dashed button.
    {
      selector: 'node[decoration = "head"]',
      style: { 'background-opacity': 0, 'border-width': 0, color: muted, 'font-size': 11, 'font-weight': 'bold', events: 'no' },
    },
    {
      selector: 'node[decoration = "more"]',
      style: { 'background-color': theme.background, 'border-style': 'dashed', 'border-color': muted, color: muted, 'font-weight': 600 },
    },
    {
      selector: 'edge',
      style: {
        width: 1.5,
        'curve-style': 'bezier',
        'line-color': line.calls,
        'target-arrow-color': line.calls,
        'target-arrow-shape': 'triangle',
        'arrow-scale': 0.9,
        // A wider target than the line itself, so a person can point at one link among many.
        'overlay-padding': 6,
        'overlay-opacity': 0,
        'font-size': 11,
        'font-weight': 'bold',
        'text-background-color': theme.background,
        'text-background-opacity': 1,
        'text-background-padding': '2px',
      },
    },
    ...FAMILIES.map((family) => ({
      selector: `edge[family = "${family}"]`,
      style: { 'line-color': line[family], 'target-arrow-color': line[family], color: line[family] },
    })),
    // The UML marks: a hollow triangle for "is a kind of", a diamond for "is part of".
    { selector: 'edge[family = "types"]', style: { 'target-arrow-fill': 'hollow', 'arrow-scale': 1.3 } },
    // Matched by naming convention across languages, never proven: dashed.
    { selector: 'edge[family = "binds"]', style: { 'target-arrow-fill': 'hollow', 'arrow-scale': 1.3, 'line-style': 'dashed' } },
    { selector: 'edge[family = "members"]', style: { 'target-arrow-shape': 'diamond', width: 1.2 } },
    { selector: 'edge[inferred = 1]', style: { 'line-style': 'dashed' } },
    { selector: 'edge.named, edge:selected', style: { label: 'data(verb)', width: 2.6 } },
    { selector: '.dimmed', style: { opacity: 0.18 } },
  ] as StylesheetJson;
}

export interface CytoscapeEngineOptions {
  /** Tests only: no container, no canvas. */
  headless?: boolean;
  /** The picture's own words (group headings, "more", link verbs), translated by the page. */
  labels?: EngineLabels;
  /** Tests only: the Cytoscape instance, once mounted. */
  expose?: (cy: Core) => void;
}

const IDLE_MS = 250;

/**
 * The Canvas tier: Cytoscape's 2D canvas with texture-on-viewport while the view moves.
 * Loaded on demand so the explorer's chunk, not the app's first load, carries it.
 * The GPU tier is this engine until a hardware run shows Cytoscape's WebGL mode is
 * faster and draws the same labels, arrows and dashes.
 */
export function createCytoscapeEngine(options: CytoscapeEngineOptions = {}): GraphEngine {
  let cy: Core | null = null;
  let drawn: GraphModel | null = null;
  /** The whole model last given, so a change of cap can redraw. */
  let latest: GraphModel | null = null;
  let handlers: EngineHandlers | null = null;
  let quality: Quality | null = null;
  let sampler = 0;
  let lastMotion = 0;
  /** Our own animated fits are not the person moving the picture: they do not count towards the frame meter. */
  let ignoreMotionUntil = 0;
  /** Kept so a redraw, a remount of the model or a resize keeps the ring and the focus mark. */
  let selected: string | null = null;
  let selectedEdge: string | null = null;
  let focused: string | null = null;
  const labels = options.labels ?? PLAIN_LABELS;
  let stopWatching: (() => void) | null = null;
  /** destroy() ran: a mount still waiting for the library must not build anything afterwards. */
  let destroyed = false;

  const applyQuality = (q: Quality) => {
    quality = q;
    if (!cy) return;
    // Cytoscape's canvas renderer reads these at draw time; the pixel ratio it forces is `forcedPixelRatio`.
    const renderer = (cy as unknown as { renderer: () => Record<string, unknown> }).renderer();
    if (renderer) {
      renderer.hideEdgesOnViewport = !q.edgesInMotion;
      renderer.forcedPixelRatio = q.pixelRatio;
    }
    cy.resize();
  };

  // Frame times only while the view moves; an idle page runs no loop. Labels are
  // dropped for the length of the motion when the quality asks for it.
  const sampleFrames = () => {
    if (!quality?.labelsInMotion) cy?.nodes().addClass('moving');
    if (sampler) return;
    let last = performance.now();
    const tick = (now: number) => {
      handlers?.onFrame(now, now - last);
      last = now;
      if (performance.now() - lastMotion < IDLE_MS) {
        sampler = requestAnimationFrame(tick);
      } else {
        sampler = 0;
        cy?.nodes().removeClass('moving');
      }
    };
    sampler = requestAnimationFrame(tick);
  };

  return {
    async mount(container, q, h) {
      const { default: cytoscape } = await import('cytoscape');
      if (destroyed) return;
      handlers = h;
      quality = q;
      cy = cytoscape({
        container: options.headless ? undefined : container,
        headless: options.headless,
        style: buildStyle(readTheme(container)),
        layout: { name: 'preset' },
        textureOnViewport: true,
        hideEdgesOnViewport: !q.edgesInMotion,
        pixelRatio: q.pixelRatio,
        minZoom: 0.1,
        maxZoom: 1.5, // a view of two nodes is fitted, not blown up to three times their size
        boxSelectionEnabled: false,
        autounselectify: false,
      });
      options.expose?.(cy);
      cy.on('tap', 'node', (e) => {
        const decoration = e.target.data('decoration');
        if (decoration === 'more') h.onShowMore(e.target.data('group'));
        else if (!decoration) h.onSelect(e.target.id());
      });
      cy.on('tap', 'edge', (e) => h.onSelectEdge(e.target.id()));
      cy.on('tap', (e) => {
        if (e.target === cy) h.onSelect(null);
      });
      cy.on('dbltap', 'node', (e) => {
        if (!e.target.data('decoration')) h.onExpand(e.target.id());
      });
      cy.on('mouseover', 'node', (e) => {
        if (e.target.data('decoration')) return;
        // What the pointer is on, and what it links to, stay bright; the links name themselves.
        const near = e.target.closedNeighborhood();
        cy!.batch(() => {
          cy!.elements().not(near).not('node[decoration]').addClass('dimmed');
          near.edges().addClass('named');
        });
        h.onHover(e.target.id(), e.renderedPosition);
      });
      cy.on('mouseout', 'node', () => {
        cy!.batch(() => cy!.elements().removeClass('dimmed named'));
        h.onHover(null);
      });
      cy.on('mouseover', 'edge', (e) => {
        e.target.addClass('named');
        h.onHoverEdge(e.target.id(), e.renderedPosition);
      });
      cy.on('mouseout', 'edge', (e) => {
        e.target.removeClass('named');
        h.onHoverEdge(null);
      });
      cy.on('viewport drag', () => {
        if (performance.now() < ignoreMotionUntil) return;
        lastMotion = performance.now();
        sampleFrames();
      });
      // Cytoscape caches where its container is. A banner appearing above it moves the container
      // without changing the window, so the cache is refreshed whenever the container resizes or the
      // pointer comes back to it, or clicks land far from where the picture is.
      if (!options.headless && typeof ResizeObserver !== 'undefined') {
        const refresh = () => cy?.resize();
        const observer = new ResizeObserver(refresh);
        observer.observe(container);
        // Where the container sits can change with no resize (a banner appears above it while the pointer is
        // inside): the position is compared on every move, and Cytoscape is told when it differs.
        let top = NaN;
        let left = NaN;
        const onMove = () => {
          const r = container.getBoundingClientRect();
          if (r.top !== top || r.left !== left) {
            top = r.top;
            left = r.left;
            refresh();
          }
        };
        container.addEventListener('pointermove', onMove);
        container.addEventListener('pointerenter', onMove);
        stopWatching = () => {
          observer.disconnect();
          container.removeEventListener('pointermove', onMove);
          container.removeEventListener('pointerenter', onMove);
        };
      }
    },

    setModel(whole) {
      if (!cy) return;
      latest = whole;
      const model = capModel(whole, quality?.hardCap ?? Infinity);
      const diff = diffModel(drawn, model, labels);
      // A new view (Open, a filter change, a link) is fitted into the picture; later additions are not.
      const first = !drawn || Object.keys(drawn.nodes).length === 0 || drawn.view !== model.view;
      cy.batch(() => {
        for (const id of diff.removeIds) cy!.getElementById(id).remove();
        cy!.add(diff.addNodes);
        cy!.add(diff.addEdges);
        for (const { id, data } of diff.updateNodes) cy!.getElementById(id).data(data);
        for (const { id, position } of diff.moveNodes) cy!.getElementById(id).position(position);
      });
      drawn = model;
      this.select(selected);
      this.selectEdge(selectedEdge);
      this.setFocus(focused);
      if (diff.addNodes.length === 0 && diff.removeIds.length === 0 && diff.moveNodes.length === 0) return;
      const duration = quality?.simplified || quality?.animate === false ? 0 : 200;
      ignoreMotionUntil = performance.now() + duration + 150;
      if (first) {
        cy.fit(undefined, 40);
      } else if (diff.addNodes.length > 0) {
        // The picture stays where it is unless some new node would be off screen: then everything is
        // brought into view, so what was just asked for is never somewhere the person cannot see.
        const view = cy.extent();
        const outside = diff.addNodes.some((n) => {
          const p = n.position as { x: number; y: number };
          return p.x < view.x1 || p.x > view.x2 || p.y < view.y1 || p.y > view.y2;
        });
        if (outside) cy.animate({ fit: { eles: cy.elements(), padding: 40 }, duration });
      } else {
        // Something was removed: close the gap it left.
        cy.animate({ fit: { eles: cy.elements(), padding: 40 }, duration });
      }
    },

    setQuality(q) {
      const capChanged = quality?.hardCap !== q.hardCap;
      applyQuality(q);
      if (capChanged && latest) this.setModel(latest);
    },

    select(id) {
      selected = id;
      if (!cy) return;
      cy.nodes(':selected').unselect();
      if (id) cy.getElementById(id).select();
    },

    selectEdge(id) {
      selectedEdge = id;
      if (!cy) return;
      cy.edges(':selected').unselect();
      if (id) cy.getElementById(id).select();
    },

    setFocus(id) {
      focused = id;
      if (!cy) return;
      cy.nodes('.focus').removeClass('focus');
      if (id) cy.getElementById(id).addClass('focus');
    },

    resize() {
      cy?.resize();
    },

    reveal(id) {
      if (!cy) return;
      if (id) cy.animate({ center: { eles: cy.getElementById(id) }, duration: quality?.simplified || quality?.animate === false ? 0 : 150 });
      else cy.fit(undefined, 40);
    },

    destroy() {
      destroyed = true;
      if (sampler) cancelAnimationFrame(sampler);
      sampler = 0;
      stopWatching?.();
      stopWatching = null;
      cy?.destroy();
      cy = null;
      drawn = null;
      latest = null;
      selected = null;
      selectedEdge = null;
      focused = null;
      handlers = null;
    },
  };
}
