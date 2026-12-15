// Colours per collection: picked by name so a collection keeps its colour across visits and in the legend.
// Mid-tone hues that hold on both the light and the dark canvas.
export const PALETTE = [
  '#3f9f78', // jade
  '#4f74d9', // blue
  '#d9883f', // orange
  '#b154c9', // purple
  '#d14d6a', // crimson
  '#2fa4b8', // cyan
  '#a39b2a', // olive-yellow
  '#7a6cdd', // violet
  '#c06a3a', // brown
  '#3a8fd1', // sky
  '#5ba33b', // grass
  '#c74fa0', // plum
] as const;

export const GROUP_COLOUR = '#8a8f98';
export const MISSING_COLOUR = '#9b9b9b';

export function hashName(name: string): number {
  let h = 2166136261;
  for (let i = 0; i < name.length; i += 1) {
    h ^= name.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

/** The same hue, darker: the outline of a node, as Neo4j draws it. */
export function darken(hex: string, by = 0.28): string {
  const n = Number.parseInt(hex.slice(1, 7), 16);
  if (Number.isNaN(n) || hex.length < 7) return hex;
  const ch = (shift: number) => Math.round(((n >> shift) & 255) * (1 - by)).toString(16).padStart(2, '0');
  return `#${ch(16)}${ch(8)}${ch(0)}`;
}

export function colourFor(collection: string): string {
  return PALETTE[hashName(collection) % PALETTE.length];
}
