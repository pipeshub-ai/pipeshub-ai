import type { ExplorerGraph } from '@/app/(main)/data-explorer/engine/model';

/** Sigma's own edge labels keep one pixel size, so they shrink beside the discs when zoomed in and vanish with the middle of their edge. */
const BASE_PX = 10;
const MIN_PX = 9;
const MAX_PX = 30;
/** Below this zoom the discs are small specks and a word beside them would dwarf them. */
const MIN_SCALE = 0.62;
/** More edges than this in one picture and none is named: the picture would be words. */
const MAX_LABELS = 300;
/** Room between a label and the ends of the part of the line it sits on, in pixels. */
const END_GAP = 6;
const FONT_FAMILY = 'Manrope, Inter, system-ui, sans-serif';

interface Point {
  x: number;
  y: number;
  r: number;
}

export interface EdgeLabelColours {
  text: string;
  /** The canvas colour, so the line breaks around a label as it does in Neo4j. */
  background: string;
}

/**
 * Edge labels drawn as text over the canvas. A label grows and shrinks with the zoom as the discs do, sits in the middle of
 * the part of its edge that is on screen (so a long edge zoomed into still names itself), turns to read left to right,
 * and is left out where the visible part of the line is too short to hold it.
 */
export class EdgeLabelOverlay {
  private readonly root: HTMLDivElement;
  private readonly pool: HTMLSpanElement[] = [];
  private readonly widths = new Map<string, number>();
  private readonly ctx: CanvasRenderingContext2D | null;

  constructor(
    container: HTMLElement,
    private readonly graph: ExplorerGraph,
    private readonly position: (id: string) => Point | null,
    private readonly scale: () => number,
    private colours: EdgeLabelColours,
  ) {
    this.root = document.createElement('div');
    this.root.setAttribute('aria-hidden', 'true');
    Object.assign(this.root.style, { position: 'absolute', inset: '0', overflow: 'hidden', pointerEvents: 'none', zIndex: '1' });
    container.appendChild(this.root);
    this.ctx = document.createElement('canvas').getContext('2d');
  }

  setColours(colours: EdgeLabelColours): void {
    this.colours = colours;
  }

  /** Text width at BASE_PX, measured once per word. */
  private width(text: string): number {
    let w = this.widths.get(text);
    if (w === undefined) {
      if (this.ctx) {
        this.ctx.font = `500 ${BASE_PX}px ${FONT_FAMILY}`;
        w = this.ctx.measureText(text).width;
      } else w = text.length * BASE_PX * 0.6;
      this.widths.set(text, w);
    }
    return w;
  }

  private element(i: number): HTMLSpanElement {
    let el = this.pool[i];
    if (!el) {
      el = document.createElement('span');
      Object.assign(el.style, {
        position: 'absolute', left: '0', top: '0', whiteSpace: 'nowrap', lineHeight: '1.25', fontWeight: '500',
        fontFamily: FONT_FAMILY, padding: '0 4px', borderRadius: '3px', transformOrigin: 'center', willChange: 'transform',
      });
      this.root.appendChild(el);
      this.pool[i] = el;
    }
    return el;
  }

  /** Places every label for the camera as it is now; call after each frame. */
  update(): void {
    const width = this.root.clientWidth;
    const height = this.root.clientHeight;
    const scale = this.scale();
    let used = 0;
    if (width > 0 && height > 0 && scale >= MIN_SCALE && this.graph.size <= MAX_LABELS) {
      const px = Math.round(Math.min(MAX_PX, Math.max(MIN_PX, BASE_PX * scale)) * 10) / 10;
      this.graph.forEachEdge((id, attrs, source, target) => {
        const text = (attrs as { label?: string }).label;
        if (!text) return;
        const a = this.position(source);
        const b = this.position(target);
        if (!a || !b) return;
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const len = Math.hypot(dx, dy);
        if (len < 1) return;
        const ux = dx / len;
        const uy = dy / len;
        // The line between the two discs, less the arrow head.
        const from = a.r + 2;
        const to = len - b.r - 8 * Math.max(scale, 0.8);
        if (to - from <= 0) return;
        // The part of it that is on screen.
        let t0 = from;
        let t1 = to;
        for (const [p, q, max] of [[a.x, ux, width], [a.y, uy, height]] as const) {
          if (Math.abs(q) < 1e-9) {
            if (p < 0 || p > max) return;
            continue;
          }
          const lo = (0 - p) / q;
          const hi = (max - p) / q;
          t0 = Math.max(t0, Math.min(lo, hi));
          t1 = Math.min(t1, Math.max(lo, hi));
        }
        if (t1 - t0 <= 0) return;
        const textWidth = (this.width(text) * px) / BASE_PX + 8;
        if (t1 - t0 < textWidth + END_GAP) return;
        const mid = (t0 + t1) / 2;
        const mx = a.x + ux * mid;
        const my = a.y + uy * mid;
        let angle = Math.atan2(dy, dx);
        if (angle > Math.PI / 2) angle -= Math.PI;
        else if (angle < -Math.PI / 2) angle += Math.PI;
        const el = this.element(used++);
        if (el.textContent !== text) el.textContent = text;
        el.style.display = '';
        el.style.fontSize = `${px}px`;
        el.style.color = this.colours.text;
        el.style.background = this.colours.background;
        el.style.transform = `translate(${mx.toFixed(1)}px, ${my.toFixed(1)}px) translate(-50%, -50%) rotate(${angle.toFixed(4)}rad)`;
        el.dataset.edge = id;
      });
    }
    for (let i = used; i < this.pool.length; i += 1) this.pool[i].style.display = 'none';
  }

  destroy(): void {
    this.root.remove();
    this.pool.length = 0;
  }
}
